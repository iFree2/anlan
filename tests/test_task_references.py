"""Two real application records, one private conversation, no model requests."""

import pytest
from test_collaboration_api import clients, command, send, start
from test_collaboration_conversation import bind, conversation, say
from test_events_postgres import dsn, run  # noqa: F401
from test_material_revisions import COMPLETE


@pytest.mark.postgres
def test_lookup_does_not_switch_or_prepare_writes(dsn):  # noqa: F811
    async def scenario():
        async with clients(dsn) as (sessions, _, _):
            actor = sessions[0]
            a = (await start(actor, COMPLETE | {"work_location_description": "A罐区"}))["task_id"]
            b = (await start(actor, COMPLETE | {"work_location_description": "B车间",
                                               "work_object_description": "B设备"}))["task_id"]
            other = (await start(sessions[3]))["task_id"]
            c = await bind(actor, await conversation(actor), a)
            c = await say(actor, c, "当前申请状态？")
            await send(actor, b, "submit", command(reviewer_user_id="reviewer"))
            c = await bind(actor, c, b)
            for question in ("A处于什么状态？", "A的当前状态是什么？",
                             "之前 A 罐区的动火申请怎么样了？",
                             "第一个动火申请什么状态？", "A罐区的申请缺哪些材料？"):
                c = await say(actor, c, question)
                assert a in c["messages"][-1]["text"] and "草稿" in c["messages"][-1]["text"]
                assert c["active_task_id"] == b and c["task_projection"]["task_id"] == b
                assert c["pending_intent"] is None
            c = await say(actor, c, "当前申请状态？")
            assert "安全审核中" in c["messages"][-1]["text"]
            c = await say(actor, c, "帮我把A罐区的申请提交了")
            assert "切换到" in c["messages"][-1]["text"] and c["pending_intent"] is None
            c = await say(actor, c, "A的当前状态？另外把作业位置改成三号罐区。")
            assert c["query_reference"]["task_id"] == a and c["pending_intent"] is None
            c = await say(actor, c, "我之前那个动火申请怎么样了？")
            ids = c["query_reference"]["candidate_task_ids"]
            assert set(ids) == {a, b} and other not in str(c)
            assert "A罐区" in c["messages"][-1]["text"]
            choice = str(ids.index(a) + 1)
            await send(actor, a, "submit", command(reviewer_user_id="reviewer"))
            before = c
            c = await say(actor, c, choice, request_id="choose")
            assert c["query_reference"]["task_id"] == a and c["active_task_id"] == b
            assert "安全审核中" in c["messages"][-1]["text"]
            assert await say(actor, before, choice, request_id="choose") == c
            c = await say(actor, c, "Z库房的申请当前状态？")
            assert "请选择" in c["messages"][-1]["text"] and c["active_task_id"] == b
            assert c["query_reference"]["task_id"] is None
            c = await say(actor, c, "选99")
            assert c["query_reference"]["task_id"] is None
            c = await say(actor, c, "切换到 " + a)
            assert c["active_task_id"] == a
    run(scenario())


def test_ambiguous_names_and_unverified_ordinal_do_not_select_an_application():
    from anlan.business_query.references import identify

    items = [{"task_id": "id-1", "location": "A罐区"},
             {"task_id": "id-2", "object": "试件 A 接缝"},
             {"task_id": "id-3", "location": "AA罐区"}]
    assert identify("A的当前状态？", proposed="A")[1].matches(items, []) == items[:2]
    assert not identify("第三项申请呢？")[1].matches(items, ["id-1", "id-2"])
    assert identify("当前申请状态？", hint="虚构任务") == (None, None)
    assert identify("当前申请是什么状态？") == (None, None)
    assert identify("申请的作业对象是试件，进度如何？", hint="试件")[1].matches(
        items, []) == items[1:2]
    assert identify("我想了解试件的进度", hint="试件")[1].matches(items, []) == items[1:2]
    assert identify("之前的任务怎么样了？")[1].matches(items, []) == []


def test_choice_is_bound_to_the_immediately_previous_result_and_revision():
    from anlan.business_query.references import previous_choice

    result = {"revision": 8, "query_reference": {
        "query_type": "application_details", "candidate_task_ids": ["one", "two"]}}
    raw = {"revision": 9, "messages": [
        {"role": "user", "status": "completed", "result": result},
        {"role": "assistant", "status": "completed", "text": "1. forged"},
        {"role": "user", "status": "pending"}]}
    assert previous_choice(raw, "第二个") == ("application_details", "two")
    assert previous_choice(raw, "选3") == ("application_details", None)
    assert previous_choice(raw, "确认") is None
    assert previous_choice(raw | {"revision": 10}, "2") is None


async def test_partial_index_or_changed_match_never_answers_for_the_active_task():
    from test_business_query import APPLICANT, AuthorizedWorkflow, BusinessQueryService

    from anlan.business_query.references import Reference

    class Index(AuthorizedWorkflow):
        async def application_index(self, actor):
            return [dict(task_id="a", location="A罐区", version=1, revision=1)], self.partial

    workflow = Index()
    gateway = BusinessQueryService(workflow)
    for partial, outcome in ((True, "selection_required"), (False, "error")):
        workflow.partial = partial
        answer = await gateway.answer(
            APPLICANT, query_type="application_status", question="A的状态？",
            active_task_id="b", explicit_task_id=None, reference=Reference("A"))
        assert answer.outcome == outcome and answer.evidence is None
    assert workflow.read_calls == [(APPLICANT, "a")]
