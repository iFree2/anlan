"""Automatic compaction retains sourced context across messages and process restarts."""

import asyncio
import copy
import importlib
import json

import httpx
import pytest
from test_conversation_model import FakeLedger, model_response
from test_events_postgres import dsn  # noqa: F401


def history(count=17):
    return {"conversation_id": "private-c", "messages": [
        dict(message_id=f"m{i}", ordinal=i + 1, role="user" if i % 2 == 0 else "assistant",
             text=("更正，A任务的位置是东区，尚未提交。" if i == 2 else
                   "B任务还缺附件，不要提交。" if i == 4 else f"讨论记录 {i}。"),
             status="completed", result={"active_task_id": "A" if i < 4 else "B"})
        for i in range(count)]}


async def compact(raw, **kw):
    module = importlib.import_module("anlan.context.conversation_summary")
    return await module.compact_history(raw, **kw)


async def test_old_corrections_survive_while_new_messages_are_kept_verbatim():
    raw = history()
    result = await compact(raw)
    assert result["report"]["trigger"] == "message_count"
    assert len(result["messages"]) <= 12
    assert result["messages"][-1] == raw["messages"][-1]
    summary = result["summary"]
    assert summary.conversation_id == raw["conversation_id"]
    assert {"A", "B"} <= {n.task_id for n in summary.notes}
    assert "东区" in summary.model_dump_json() and "不要提交" in summary.model_dump_json()
    assert len(summary.model_dump_json().encode()) <= 6144
    for note in summary.notes:
        source = next(m for m in raw["messages"] if m["message_id"] == note.source_id)
        assert note.quote in source["text"] and note.role == source["role"]


async def test_summary_reuses_persisted_checkpoint_and_rejects_foreign_or_forged_quotes():
    raw = history()
    saved = await compact(raw)
    raw["messages"][-1]["result"]["context_summary"] = saved["summary"].model_dump()
    restored = await compact(copy.deepcopy(raw))
    assert restored["summary"] == saved["summary"]
    assert restored["report"]["trigger"] is None
    raw["messages"][-1]["result"]["context_summary"]["conversation_id"] = "foreign-c"
    assert (await compact(raw))["report"]["trigger"] == "message_count"
    raw["messages"][-1]["result"]["context_summary"] = saved["summary"].model_dump()
    raw["messages"][-1]["result"]["context_summary"]["notes"][0]["quote"] = "伪造的批准"
    assert "伪造的批准" not in (await compact(raw))["summary"].model_dump_json()


async def test_byte_pressure_compacts_before_twelve_messages_and_never_changes_current_input():
    raw = history(5)
    for m in raw["messages"][:-1]:
        m["text"] = "早期说明。" * 600
    raw["messages"][-1]["text"] = "这次只查询B，不要改A。"
    result = await compact(raw)
    assert result["report"]["trigger"] == "input_bytes"
    assert result["summary"] and result["messages"][-1] == raw["messages"][-1]
    assert len(result["messages"]) < len(raw["messages"])


async def test_live_summarizer_is_audited_and_cannot_invent_sources():
    module = importlib.import_module("anlan.context.conversation_summary")
    from anlan.llm.config import ModelConfig

    requests = []
    ledger = FakeLedger()

    async def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return model_response({"selected_ids": ["invented-source"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model = module.DeepSeekHistorySummarizer(ModelConfig(api_key="fake"), client, ledger)
        result = await compact(history(), summarizer=model, run_id="summary-test")
    assert result["report"]["fallback"] == "invalid_output"
    assert len(requests) == len(ledger.reserved) == 1
    assert ledger.finished[0][1] == "failed"
    assert "东区" in result["summary"].model_dump_json()
    assert "invented-source" not in result["summary"].model_dump_json()


async def test_cancel_is_propagated_without_a_fallback_request():
    class Cancel:
        async def select(self, candidates, *, run_id):
            raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await compact(history(), summarizer=Cancel())


@pytest.mark.postgres
def test_summary_is_durable_and_in_both_classifier_and_responder_context(dsn):  # noqa: F811
    from test_conversation_service import service, unique
    from test_events import OWNER
    from test_events_postgres import run

    from anlan.conversation.service import ConversationService
    from anlan.llm.conversation import ScriptedConversationModel

    class Observe(ScriptedConversationModel):
        contexts = []
        async def classify(self, context, **kw):
            self.contexts.append(context)
            return await super().classify(context, **kw)
        async def respond(self, context, **kw):
            self.contexts.append(context)
            return await super().respond(context, **kw)

    async def scenario():
        svc, workflow, factory = service(dsn)
        observer = Observe()
        factory.model = observer
        c = await svc.create(OWNER, request_id=unique("summary"))
        for i in range(9):
            c = await svc.message(OWNER, c["conversation_id"], request_id=f"t{i}",
                                  expected_revision=c["revision"],
                                  text=("更正，A任务的位置是东区，尚未提交。"
                                        if i == 0 else "讨论记录"))
        assert c.get("context_summary"), "long conversations must persist a summary"
        assert observer.contexts[-1].history_summary == observer.contexts[-2].history_summary
        assert "东区" in observer.contexts[-1].history_summary.model_dump_json()
        args = dict(identity=OWNER, conversation_id=c["conversation_id"], request_id="restart",
                    expected_revision=c["revision"], text="继续讨论")
        restarted = ConversationService(svc.store, factory, workflow)
        first = await restarted.message(**args)
        count = len(observer.contexts)
        assert await restarted.message(**args) == first
        assert len(observer.contexts) == count
        foreign = await svc.create(OWNER, request_id=unique("other"))
        foreign = await svc.message(OWNER, foreign["conversation_id"], request_id="one",
                                   expected_revision=foreign["revision"], text="你好")
        assert foreign.get("context_summary") is None
    run(scenario())


async def test_valid_model_selection_is_merged_with_host_protected_notes():
    module = importlib.import_module("anlan.context.conversation_summary")
    from anlan.llm.config import ModelConfig

    ledger = FakeLedger()
    async def handler(request):
        body = json.loads(request.content)
        candidates = json.loads(body["messages"][1]["content"])
        key = next(k for k, n in candidates.items() if "讨论" in n["quote"])
        return model_response({"selected_ids": [key]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model = module.DeepSeekHistorySummarizer(ModelConfig(api_key="fake"), client, ledger)
        result = await compact(history(), summarizer=model, run_id="valid")
    assert result["report"]["fallback"] is None
    assert result["report"]["attempt_id"] == "attempt-1"
    assert result["report"]["usage"]["total_tokens"] == 2
    assert "东区" in result["summary"].model_dump_json()
    assert "不要提交" in result["summary"].model_dump_json()
    assert ledger.finished[0][1] == "succeeded"


@pytest.mark.parametrize("failure", ["timeout", "budget", "http"])
async def test_summary_failure_preserves_corrections_without_a_retry(failure):
    module = importlib.import_module("anlan.context.conversation_summary")
    from anlan.llm.config import ModelConfig

    ledger = FakeLedger()
    calls = []
    async def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("PRIVATE", request=request)
        return httpx.Response(503)
    if failure == "budget":
        async def reserve(*args):
            raise RuntimeError("PRIVATE")
        ledger.reserve = reserve
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model = module.DeepSeekHistorySummarizer(ModelConfig(api_key="fake"), client, ledger)
        result = await compact(history(), summarizer=model, run_id="failure")
    assert result["report"]["fallback"] in {
        "model_timeout", "budget_unavailable", "model_unavailable"}
    assert len(calls) == (0 if failure == "budget" else 1)
    assert "东区" in result["summary"].model_dump_json()
    assert "PRIVATE" not in json.dumps(result["report"])


async def test_short_conversation_does_not_spend_a_summary_request():
    class Unexpected:
        async def select(self, *args, **kw):
            raise AssertionError("short conversation must not invoke a summary model")
    result = await compact(history(3), summarizer=Unexpected())
    assert result["summary"] is None and result["report"]["trigger"] is None


async def test_correction_in_the_middle_of_a_long_sentence_is_retained():
    raw = history()
    raw["messages"][2]["text"] = "背景" * 250 + "更正，A任务位置在东区，不要提交" + "背景" * 250
    result = await compact(raw)
    assert "A任务位置在东区" in result["summary"].model_dump_json()


async def test_large_task_projection_triggers_compaction_before_the_message_limit():
    raw = history(5)
    result = await compact(raw, context_overhead_bytes=13000)
    assert result["report"]["trigger"] == "input_bytes"
    assert result["summary"] is not None
    assert result["messages"][-1] == raw["messages"][-1]


async def test_incremental_summary_stays_bounded_and_current_input_is_not_truncated():
    from anlan.llm.conversation import ConversationContext, VisibleMessage, serialize_context

    raw = history()
    first = await compact(raw)
    raw["messages"][-1]["result"]["context_summary"] = first["summary"].model_dump()
    for i in range(17, 26):
        raw["messages"].append(dict(message_id=f"m{i}", ordinal=i + 1, role="user",
                                    text="最近更正，B仍缺附件。", status="completed", result={}))
    second = await compact(raw)
    assert second["summary"].through > first["summary"].through
    assert len(second["summary"].model_dump_json().encode()) <= 6144
    message = "当前只查询B，不要提交。" * 100
    context = ConversationContext(status="idle", history_summary=second["summary"],
                                  messages=[VisibleMessage(role="user", text=message)])
    value = json.loads(serialize_context(context))
    assert value["messages"][-1]["text"] == message
    with pytest.raises(ValueError):
        serialize_context(context.model_copy(update={
            "messages": [VisibleMessage(role="user", text="字" * 8000)]}))
