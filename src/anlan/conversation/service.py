"""One-message conversation orchestration with durable recovery boundaries."""

import json
import re

from anlan.business_query.references import (
    Reference,
    identify,
    named_write,
    previous_choice,
    session_order,
)
from anlan.common.errors import AccessDenied, InvalidTransition, TaskBusy
from anlan.context.conversation_summary import compact_history
from anlan.conversation.contracts import (
    BUSINESS_QUERY_INTENTS,
    COLLABORATION_INTENTS,
    ConversationState,
    FrozenCollaborationCommand,
    FrozenQueryFollowUp,
    IntentProposal,
    PendingIntent,
)
from anlan.conversation.policy import RouteAction, RouteDecision, decide
from anlan.infrastructure.observability import record_event, request_trace
from anlan.llm.conversation import (
    ConversationContext,
    VisibleMessage,
    _scripted_query_intent,
    _scripted_query_write,
    _unsafe_write_text,
)
from anlan.workflows.material_contracts import LABELS, QUESTIONS


class ConversationService:
    def __init__(self, store, model_factory, workflow, business_queries=None):
        self.store = store
        self._model_factory = model_factory
        self.workflow = workflow
        self.business_queries = business_queries

    async def create(self, identity, *, request_id):
        await self.store.initialize()
        created = await self.store.create(identity, request_id)
        return await self.snapshot_from_store(identity, created)

    async def list(self, identity, *, limit=20):
        return [
            await self.snapshot_from_store(identity, value)
            for value in await self.store.list(identity, limit)
        ]

    async def snapshot(self, identity, conversation_id):
        return await self.snapshot_from_store(
            identity, await self.store.get(identity, conversation_id)
        )

    async def message(
        self,
        identity,
        conversation_id,
        *,
        request_id,
        expected_revision,
        text,
        proposal_override=None,
    ):
        reservation = await self.store.reserve_message(
            identity, conversation_id, request_id, expected_revision, text,
            **({'request_metadata': proposal_override} if proposal_override else {}),
        )
        if reservation.get("result") is not None:
            reference = reservation["result"].get("query_reference")
            if reference is not None:
                if self.business_queries is None:
                    raise AccessDenied("业务查询暂不可重放")
                await self.business_queries.validate_replay(identity, reference, text)
            if hasattr(self.workflow, 'validate_cached'):
                await self.workflow.validate_cached(identity, reservation['result'])
            return self._replay_result(reservation["result"])
        with request_trace(identity.tenant_id, identity.user_id, conversation_id,
                           reservation["message_id"], text) as trace:
            result = await self._process_message(
                identity, conversation_id, reservation, text, proposal_override)
            trace.update(output={"outcome": result.get("error_category", "completed")})
            return result

    async def _process_message(
        self, identity, conversation_id, reservation, text, proposal_override
    ):
        async with self.store.operation_lock(
            identity, conversation_id, reservation["message_id"]
        ):
            raw = await self.store.get(identity, conversation_id)
            route = next(
                (
                    value
                    for value in raw["routes"]
                    if value["message_id"] == reservation["message_id"]
                ),
                None,
            )
            models = self._model_factory()
            projection = await self._task_projection(identity, raw)
            state = self._state(raw)
            role = self.workflow.role(identity) if hasattr(self.workflow, 'role') else None
            context = self._context(raw, state, projection, collaboration_role=role)
            overhead = len(json.dumps(context.model_dump(
                mode="json", exclude={"messages", "history_summary"}), ensure_ascii=False).encode())
            raw["_compaction"] = await compact_history(
                raw, summarizer=getattr(models, "summarizer", None),
                run_id=f"conversation:{reservation['message_id']}:summary",
                context_overhead_bytes=overhead)
            record_event("context.compaction", raw["_compaction"]["report"])
            context = self._context(raw, state, projection, collaboration_role=role)
            record_event("context.assembly", {
                "messages_count": len(context.messages),
                "summary_present": context.history_summary is not None,
                "active_task_id": raw["active_task_id"], "stage": "conversation_prepared"})
            if route is None:
                try:
                    choice = previous_choice(raw, text) if role and not proposal_override else None
                    if choice:
                        proposal = IntentProposal(
                            intent="query_" + choice[0], target_task_id=choice[1],
                            user_explanation="选择上轮查询候选",
                            classifier_version="query-choice-v1")
                    else:
                        proposal = proposal_override or await models.classifier.classify(
                            context, run_id=f"conversation:{reservation['message_id']}:classify"
                        )
                    # A model may describe citations, but it can never select an adopted
                    # citation.  Only the dedicated deterministic HTTP route supplies the
                    # special classifier marker consumed by the collaboration adapter.
                    if proposal_override is None and proposal.collaboration is not None:
                        collaboration = proposal.collaboration.model_copy(
                            update={"applied_knowledge_citation_ids": []}
                        )
                        proposal = proposal.model_copy(update={"collaboration": collaboration})
                except Exception:
                    return await self.store.fail_message(
                        identity,
                        conversation_id,
                        reservation["message_id"],
                        "classifier_failure",
                    )
                if not choice:
                    proposal = self._constrain_proposal(state, text, proposal)
                    if (role and not proposal_override and named_write(text)
                            and proposal.intent not in BUSINESS_QUERY_INTENTS
                            and proposal.intent not in {"switch_or_create_task",
                                                        "reject_pending_intent"}
                            and not _unsafe_write_text(text)):
                        proposal = IntentProposal(
                            intent="casual_chat", user_explanation="请先选择要修改的申请",
                            classifier_version="named-write-v1")
                if hasattr(self.workflow, 'constrain'):
                    proposal = self.workflow.constrain(identity, proposal)
                try:
                    decision = decide(state, proposal)
                    if (decision.action is RouteAction.EXECUTE_BUSINESS_QUERY
                            and proposal.query_write and not proposal.task_hint
                            and identify(text, proposal.target_task_id)[1] is None):
                        follow_up = await self._freeze_query_follow_up(
                            identity, conversation_id, reservation["message_id"], state, proposal)
                        decision = decision.model_copy(update={"query_follow_up": follow_up})
                    if decision.action is RouteAction.ASK_COLLABORATION_CONFIRMATION:
                        frozen = await self.workflow.freeze(
                            identity, conversation_id, reservation['message_id'],
                            state.active_task_id, proposal)
                        decision = decision.model_copy(update={'collaboration': frozen})
                except (InvalidTransition, AccessDenied, ValueError):
                    await self.store.fail_message(
                        identity,
                        conversation_id,
                        reservation["message_id"],
                        "policy_conflict",
                    )
                    raise
                if (
                    decision.action is RouteAction.SUBMIT_TASK_INPUT
                    and projection is not None
                    and projection.get("status") != "unavailable"
                ):
                    decision = decision.model_copy(
                        update={
                            "task_revision": projection["revision"],
                            "task_status": projection["status"],
                        }
                    )
                await self.store.save_route(
                    identity,
                    conversation_id,
                    reservation["message_id"],
                    proposal,
                    decision,
                )
            else:
                proposal = IntentProposal.model_validate(route["proposal"])
                decision = RouteDecision.model_validate(route["decision"])
            record_event("conversation.route", {
                "intent": proposal.intent, "action": decision.action.value,
                "active_task_id": raw["active_task_id"], "target_task_id": decision.target_task_id,
                "query_type": decision.query_type, "business_write": decision.business_write})
            try:
                result = await self._execute(
                    identity,
                    raw,
                    reservation,
                    proposal,
                    decision,
                    models,
                    projection,
                )
            except AccessDenied:
                if decision.action is RouteAction.EXECUTE_BUSINESS_QUERY:
                    return await self.store.fail_message(
                        identity, conversation_id, reservation["message_id"], "query_failure")
                await self.store.fail_message(
                    identity,
                    conversation_id,
                    reservation["message_id"],
                    "workflow_not_found",
                )
                raise
            except (InvalidTransition, TaskBusy):
                if decision.action is RouteAction.EXECUTE_BUSINESS_QUERY:
                    return await self.store.fail_message(
                        identity, conversation_id, reservation["message_id"], "query_failure")
                await self.store.fail_message(
                    identity,
                    conversation_id,
                    reservation["message_id"],
                    "workflow_conflict",
                )
                raise
            except Exception:
                category = (
                    "query_failure" if decision.action is RouteAction.EXECUTE_BUSINESS_QUERY else
                    "chat_failure"
                    if decision.action is RouteAction.REPLY_ONLY
                    else "workflow_failure"
                )
                return await self.store.fail_message(
                    identity, conversation_id, reservation["message_id"], category
                )
            compaction = raw["_compaction"]
            if compaction["summary"] is not None:
                result["context_summary"] = compaction["summary"].model_dump(mode="json")
                result["context_compaction"] = compaction["report"]
            return await self.store.finish_message(
                identity, conversation_id, reservation["message_id"], result
            )

    async def _execute(
        self, identity, raw, reservation, proposal, decision, models, projection
    ):
        conversation_id = raw["conversation_id"]
        message_id = reservation["message_id"]
        action = decision.action
        assistant = None
        query_reference = None

        if action is RouteAction.ASK_COLLABORATION_CONFIRMATION:
            candidate = proposal.model_dump(mode='json')
            candidate['collaboration'] = decision.collaboration.model_dump(mode='json')
            await self.store.set_pending_intent(identity, conversation_id, message_id, candidate)
            assistant = '请核对协作动作、申请编号、双版本与完整说明；确认后才会提交。'
        elif action is RouteAction.EXECUTE_COLLABORATION:
            await self.workflow.execute(identity, decision.collaboration)
            await self.store.confirm_pending_intent(
                identity, conversation_id, message_id, action='execute_collaboration')
            assistant = '已执行确认的协作动作。材料核查完成不代表作业批准或开工授权。'
        elif action in {
            RouteAction.ASK_CONFIRMATION,
            RouteAction.ASK_TASK_INPUT_CONFIRMATION,
            RouteAction.ASK_TASK_SWITCH,
        }:
            fields = dict(decision.fields)
            if raw["pending_intent"] is not None:
                fields = raw["pending_intent"]["candidate"].get("fields", {}) | fields
            candidate = proposal.model_dump(mode="json") | {"fields": fields}
            if action is RouteAction.ASK_TASK_SWITCH:
                candidate["intent"] = "switch_or_create_task"
            await self.store.set_pending_intent(
                identity, conversation_id, message_id, candidate
            )
            if action is RouteAction.ASK_TASK_SWITCH:
                assistant = (
                    "当前任务会保留。请明确选择“新建另一项任务”，"
                    "或输入“切换到 <任务标识>”；未经归属校验不会切换。"
                )
            else:
                summary = "；".join(
                    f"{LABELS[name]}：{value}" for name, value in fields.items()
                )
                assistant = (
                    f"请确认是否按以上信息继续（{summary or '尚未提取到明确字段'}）；"
                    "确认前不会创建或修改动火任务。"
                )
        elif action is RouteAction.PREPARE_NEW_TASK:
            candidate = proposal.model_dump(mode="json") | {
                "intent": "hot_work_candidate",
                "fields": dict(decision.fields),
                "requires_confirmation": True,
                "target_task_id": None,
            }
            await self.store.set_pending_intent(
                identity, conversation_id, message_id, candidate
            )
            assistant = "旧任务已保留。请再次确认是否创建这项新的动火任务。"
        elif action is RouteAction.REJECT_PENDING_INTENT:
            await self.store.reject_pending_intent(identity, conversation_id, message_id)
            assistant = "已放弃这次待确认内容，没有修改动火任务。"
        elif action is RouteAction.START_HOT_WORK:
            workflow = await self.workflow.start(
                identity, conversation_id, message_id, decision.fields
            )
            await self.store.bind_task(
                identity, conversation_id, raw["revision"], workflow.projection.task_id
            )
            projection = workflow.projection.model_dump(mode="json")
            question = next(iter(projection.get("issue_questions", [])), None)
            if question is None:
                missing = projection.get("missing_fields", [])
                question = QUESTIONS[missing[0]] if missing else None
            assistant = "已按你的确认创建动火材料任务。"
            if question:
                assistant += " 下一步：" + question
            elif hasattr(self.workflow, 'role') and self.workflow.role(identity) == 'applicant':
                if projection['semantic_status'] == 'failed':
                    assistant += ' 材料分析未完成，申请仍为草稿；请核对后重试材料流程。'
                else:
                    assistant += (' 材料规则检查已结束，语义未核查。' if
                                  projection['semantic_status'] == 'offline_not_checked' else
                                  ' 材料分析已完成。')
                    assistant += '申请仍为草稿待提交；请选择安全人员并确认提交。'
            else:
                assistant += " 当前材料已进入人工复核，详情见侧栏。"
        elif action is RouteAction.SUBMIT_TASK_INPUT:
            if decision.active_task_id is None:
                raise InvalidTransition("活动任务投影不可用")
            task_revision = decision.task_revision
            task_status = decision.task_status
            if task_revision is None or task_status is None:
                if projection is None or projection.get("status") == "unavailable":
                    raise InvalidTransition("活动任务投影不可用")
                task_revision, task_status = projection["revision"], projection["status"]
            workflow = await self.workflow.submit(
                identity,
                conversation_id,
                message_id,
                decision.active_task_id,
                task_revision,
                decision.fields,
                task_status,
            )
            if raw["pending_intent"] is not None:
                await self.store.confirm_pending_intent(
                    identity, conversation_id, message_id
                )
            projection = workflow.projection.model_dump(mode="json")
            assistant = "已提交补充材料；任务最新状态以侧栏为准。"
            if projection.get('issue_questions'):
                assistant += ' 下一步：' + projection['issue_questions'][0]
            elif projection['semantic_status'] == 'failed':
                assistant += ' 本轮材料分析未完成，请核对后重试材料流程。'
        elif action is RouteAction.PAUSE_TASK:
            await self.store.pause_task(identity, conversation_id, message_id)
            assistant = "已暂停当前会话中的任务引导，业务任务本身未被取消。"
        elif action is RouteAction.RECOVER_TASK:
            shared = hasattr(self.workflow, 'role') and self.workflow.role(identity) is not None
            method = self.workflow.read if shared else self.workflow.recover
            workflow = await method(identity, decision.active_task_id)
            await self.store.activate_task(identity, conversation_id, message_id)
            projection = workflow.projection.model_dump(mode="json")
            assistant = "已恢复当前任务引导；任务最新状态以侧栏为准。"
        elif action is RouteAction.DETACH_TASK:
            await self.store.detach_task(identity, conversation_id, message_id)
            projection = None
            assistant = "已结束当前会话的任务引导，业务任务本身没有被修改。"
        elif action is RouteAction.SWITCH_TASK:
            if decision.target_task_id is None:
                raise InvalidTransition("切换任务需要明确的任务标识")
            workflow = await self.workflow.read(identity, decision.target_task_id)
            await self.store.bind_task(
                identity, conversation_id, raw["revision"], decision.target_task_id
            )
            projection = workflow.projection.model_dump(mode="json")
            assistant = "已切换到你有权访问的已有任务，原任务仍保留。"
        elif action is RouteAction.EXECUTE_BUSINESS_QUERY:
            if self.business_queries is None or decision.query_type is None:
                raise InvalidTransition("业务查询服务未配置")
            options = {}
            target = decision.target_task_id
            if decision.query_type != "safety_knowledge" and hasattr(
                    self.workflow, "application_index"):
                if proposal.classifier_version == "query-choice-v1":
                    reference = None if target else Reference()
                else:
                    target, reference = identify(reservation["text"], target, proposal.task_hint)
                if reference is not None:
                    options = {"reference": reference, "order": session_order(raw)}
            answer = await self.business_queries.answer(
                identity, query_type=decision.query_type, question=reservation["text"],
                active_task_id=raw["active_task_id"], explicit_task_id=target,
                source_message_id=message_id, **options)
            assistant = answer.text
            if hasattr(self.business_queries, "replay_reference"):
                query_reference = self.business_queries.replay_reference(
                    answer, decision.query_type)
            if (decision.query_follow_up is not None and answer.outcome == "ok"
                    and not options and target in {None, raw["active_task_id"]}):
                await self.store.set_pending_intent(
                    identity, conversation_id, message_id,
                    decision.query_follow_up.model_dump(mode="json"))
                assistant += " 另有一项修改待你确认；确认前不会写入业务状态。"
            elif (proposal.query_write and proposal.query_write.intent == "task_input_candidate"
                  and hasattr(self.workflow, "role")
                  and self.workflow.role(identity) == "safety_manager"):
                assistant += " 当前身份无权修改材料。"
        elif action is RouteAction.REPLY_ONLY and proposal.classifier_version == "named-write-v1":
            assistant = ("请先在“我的申请”中选择要操作的申请，或输入“切换到 <任务标识>”，"
                         "再发起并确认修改。此次没有修改申请。")
        elif action is RouteAction.REPLY_ONLY:
            reply = await models.responder.respond(
                self._context(raw, self._state(raw), projection,
                              collaboration_role=(self.workflow.role(identity)
                                  if hasattr(self.workflow, 'role') else None)),
                run_id=f"conversation:{message_id}:chat",
            )
            assistant = reply.text
        else:
            raise InvalidTransition("不支持的会话路由动作")

        await self.store.append_assistant_message(
            identity, conversation_id, message_id, assistant
        )
        latest = await self.store.get(identity, conversation_id)
        result = await self.snapshot_from_store(
            identity, latest, completing_message_id=message_id
        )
        if query_reference is not None:
            result["query_reference"] = query_reference
        return result

    async def _freeze_query_follow_up(self, identity, conversation_id, message_id, state, proposal):
        if (not state.active_task_id or state.pending_intent is not None
                or proposal.target_task_id not in {None, state.active_task_id}):
            return None
        candidate = IntentProposal(**proposal.query_write.model_dump(), requires_confirmation=True,
                                   user_explanation="查询后的独立待确认请求",
                                   classifier_version=proposal.classifier_version)
        if hasattr(self.workflow, "constrain"):
            candidate = self.workflow.constrain(identity, candidate)
        try:
            route = decide(state, candidate)
            if route.action is RouteAction.ASK_TASK_INPUT_CONFIRMATION:
                return FrozenQueryFollowUp(intent=candidate.intent, fields=candidate.fields)
            if route.action is RouteAction.ASK_COLLABORATION_CONFIRMATION:
                frozen = await self.workflow.freeze(identity, conversation_id, message_id,
                                                    state.active_task_id, candidate)
                return FrozenQueryFollowUp(intent=candidate.intent, collaboration=frozen)
        except (InvalidTransition, AccessDenied, ValueError):
            return None
        return None

    async def snapshot_from_store(self, identity, raw, *, completing_message_id=None):
        projection = await self._task_projection(identity, raw)
        visible = [
            {
                "message_id": item["message_id"],
                "ordinal": item["ordinal"],
                "role": item["role"],
                "text": item["text"],
                "status": (
                    "completed"
                    if item["message_id"] == completing_message_id
                    else item["status"]
                ),
            }
            for item in raw["messages"]
        ]
        source_pending = raw["pending_intent"]
        pending = None
        if source_pending is not None:
            pending = {
                "intent_id": source_pending["intent_id"],
                "revision": source_pending["revision"],
                "kind": source_pending["candidate"]["intent"],
                "fields": source_pending["candidate"].get("fields", {}),
            }
            if source_pending['candidate']['intent'] in COLLABORATION_INTENTS:
                pending['collaboration'] = source_pending['candidate']['collaboration']
        actions = ["send_message"]
        if pending is not None:
            actions.extend(["confirm_pending_intent", "reject_pending_intent"])
        if raw["status"] == "active_hot_work":
            actions.extend(["pause_task", "cancel_task"])
        if raw["status"] == "paused":
            actions.extend(["resume_task", "cancel_task"])
        role = self.workflow.role(identity) if hasattr(self.workflow, 'role') else None
        business_messages = []
        if role is not None and projection and projection.get('collaboration'):
            business_messages = projection['collaboration']['events']
        return {
            "conversation_id": raw["conversation_id"],
            "status": raw["status"],
            "revision": raw["revision"],
            "active_task_id": raw["active_task_id"],
            "pending_intent": pending,
            "messages": visible,
            "task_projection": projection,
            "allowed_actions": actions,
            'collaboration_role': role,
            'business_messages': business_messages,
        }

    async def _task_projection(self, identity, raw):
        task_id = raw.get("active_task_id")
        if task_id is None:
            return None
        try:
            result = await self.workflow.read(identity, task_id)
        except (AccessDenied, InvalidTransition, TaskBusy):
            return {
                "task_id": task_id,
                "status": "unavailable",
                "recoverable": True,
                "error": "task_projection_unavailable",
            }
        value = result.projection.model_dump(mode='json')
        if hasattr(self.workflow, 'role'):
            value['collaboration_role'] = self.workflow.role(identity)
        return value

    @staticmethod
    def _state(raw):
        pending = None
        if raw["pending_intent"] is not None:
            value = raw["pending_intent"]
            candidate = value["candidate"]
            pending = PendingIntent(
                intent_id=value["intent_id"],
                kind=candidate["intent"],
                fields=candidate.get("fields", {}),
                revision=value["revision"],
                collaboration=(FrozenCollaborationCommand.model_validate(
                    candidate['collaboration']) if candidate['intent'] in
                    COLLABORATION_INTENTS else None),
            )
        return ConversationState(
            conversation_id=raw["conversation_id"],
            revision=raw["revision"],
            status=raw["status"],
            active_task_id=raw["active_task_id"],
            pending_intent=pending,
        )

    @staticmethod
    def _context(raw, state, projection, *, collaboration_role=None):
        compaction = raw.get("_compaction")
        visible = compaction["messages"] if compaction else raw["messages"]
        visible = [
            item for item in visible
            if item["role"] in {"user", "assistant", "system_event"}
        ][-12:]
        return ConversationContext(
            status=state.status,
            messages=[
                VisibleMessage(role=item["role"], text=item["text"])
                for item in visible
            ],
            pending_intent=state.pending_intent,
            task_projection=projection,
            collaboration_role=collaboration_role or (projection or {}).get('collaboration_role'),
            history_summary=compaction["summary"] if compaction else None,
        )

    @staticmethod
    def _constrain_proposal(state, text, proposal):
        """Apply deterministic text safety gates before trusting a model proposal."""
        normalized = text.strip().rstrip("。！! ")
        query_intent = _scripted_query_intent(text)
        if query_intent or proposal.intent in BUSINESS_QUERY_INTENTS:
            target = proposal.target_task_id
            hint = proposal.task_hint
            return proposal.model_copy(update={
                "intent": query_intent or proposal.intent, "fields": {},
                "collaboration": None, "requires_confirmation": False,
                "query_write": _scripted_query_write(text),
                "target_task_id": target if target and target in text else None,
                "task_hint": hint if hint and hint in text else None,
            })
        if (proposal.intent in {"task_input_candidate", "hot_work_candidate",
                                "switch_or_create_task", "resume_task", "pause_task", "cancel_task",
                                "switch_task", *COLLABORATION_INTENTS}
                and _unsafe_write_text(text)):
            return ConversationService._reply_only(proposal)
        negative_material_markers = (
            "不要把",
            "别把",
            "不要改",
            "别改",
            "不想补充",
            "不要补充",
        )
        if (
            state.status == "active_hot_work"
            and any(marker in normalized for marker in negative_material_markers)
            and proposal.intent
            in {"task_input_candidate", "hot_work_candidate", "switch_or_create_task"}
        ):
            return ConversationService._reply_only(proposal)
        if proposal.intent == "switch_task":
            match = re.fullmatch(r"切换到\s*([A-Za-z0-9._:-]{1,100})", normalized)
            if match is None or match.group(1) != proposal.target_task_id:
                return ConversationService._reply_only(proposal)

        pending = state.pending_intent
        if pending is None:
            return proposal
        affirmative_choices = {"确认", "确认申请", "同意", "是的", "确认继续"}
        explicit_new_choices = {
            "新建",
            "新建任务",
            "创建新任务",
            "新建另一项任务",
            "明确新建另一项任务",
        }
        if proposal.intent == "confirm_pending_intent":
            allowed = (
                normalized in explicit_new_choices
                if pending.kind == "switch_or_create_task"
                else normalized in affirmative_choices
            )
            return proposal if allowed else ConversationService._reply_only(proposal)
        if (
            pending.kind == "task_input_candidate"
            and state.active_task_id
            and proposal.intent
            not in {"casual_chat", "reject_pending_intent", "task_input_candidate", "switch_task"}
        ):
            return ConversationService._reply_only(proposal)
        if pending.kind != "switch_or_create_task":
            return proposal
        if proposal.intent in {"casual_chat", "reject_pending_intent", "switch_task"}:
            return proposal
        return ConversationService._reply_only(proposal)

    @staticmethod
    def _reply_only(proposal):
        return proposal.model_copy(
            update={
                "intent": "casual_chat",
                "fields": {},
                "requires_confirmation": False,
                "target_task_id": None,
                "query_write": None,
            }
        )

    @staticmethod
    def _replay_result(result):
        if result.get("error_category") == "workflow_not_found":
            raise AccessDenied("消息关联的任务不存在或当前身份无权访问")
        if result.get("error_category") in {"policy_conflict", "workflow_conflict"}:
            raise InvalidTransition("消息处理冲突；请读取最新会话状态")
        return result

    async def bind(self, identity, conversation_id, *, expected_revision, task_id):
        # Both resources are authorized before any private conversation binding changes.
        await self.store.get(identity, conversation_id)
        await self.workflow.read(identity, task_id)
        async with self.store.binding_lock(identity, conversation_id):
            await self.workflow.read(identity, task_id)
            await self.store.bind_task(identity, conversation_id, expected_revision, task_id,
                                       external=True)
        return await self.snapshot(identity, conversation_id)
