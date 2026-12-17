"""Langfuse must correlate concurrent requests without exporting private payloads."""

import asyncio
import importlib
import json

import httpx
import pytest
from test_conversation_model import FakeLedger, model_response
from test_events_postgres import dsn  # noqa: F401

from anlan.llm.config import ModelConfig
from anlan.llm.gateway import ModelGateway


def module():
    return importlib.import_module("anlan.infrastructure.observability")


class Observation:
    def __init__(self, client, fields):
        self.client, self.fields = client, fields
        self.fields["updates"] = []
    def __enter__(self):
        self.client.events.append(self.fields)
        return self
    def __exit__(self, *exc):
        return False
    def update(self, **kw):
        self.fields["updates"].append(kw)
    def get_trace_id(self):
        return "a" * 32


class Client:
    def __init__(self):
        self.events = []
    def start_as_current_observation(self, **kw):
        return Observation(self, kw)
    def flush(self):
        return None
    def shutdown(self):
        return None


async def test_gateway_exports_usage_and_links_to_request_without_secrets_or_raw_text():
    obs = module()
    client = Client()
    ledger = FakeLedger()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: model_response({"ok": True}))) as http:
        gateway = ModelGateway(ModelConfig(api_key="PRIVATE-API-KEY"), http, ledger)
        with obs.use_client(client):
            with obs.request_trace("tenant-private", "user-private", "conversation-private",
                                   "message-private", "PRIVATE-TEXT") as request:
                parsed, _, _ = await gateway.call({
                    "model": "deepseek-flash",
                    "messages": [{"role": "user", "content": "PRIVATE-CONTEXT"}],
                }, lambda envelope: {"ok": True}, "run-private")
                request.update(output={"outcome": "ok"})
    assert parsed == {"ok": True}
    generations = [e for e in client.events if e.get("as_type") == "generation"]
    assert len(generations) == 1
    assert any(u.get("usage_details", {}).get("total") == 2 for u in generations[0]["updates"])
    exported = json.dumps(client.events)
    assert all(v not in exported for v in ("PRIVATE", "tenant-private", "user-private",
                                          "conversation-private", "message-private", "run-private"))
    assert "sha256" in exported and "bytes" in exported


async def test_export_failure_and_task_cancellation_do_not_change_model_behavior():
    obs = module()
    class Broken(Client):
        def start_as_current_observation(self, **kw):
            raise RuntimeError("PRIVATE")
    with obs.use_client(Broken()):
        with obs.request_trace("t", "u", "c", "m", "text"):
            assert obs.record_event("context.assembly", {"bytes_used": 20}) is False
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: model_response({"ok": True}))) as http:
        gateway = ModelGateway(ModelConfig(api_key="fake"), http, FakeLedger())
        with obs.use_client(Broken()):
            parsed, _, _ = await gateway.call({"model": "deepseek-flash"}, lambda x: 7, "r")
            assert parsed == 7


async def test_async_request_ids_are_isolated():
    obs = module()
    client = Client()
    async def work(tenant, conversation):
        with obs.request_trace(tenant, "user", conversation, "msg", "text"):
            before = obs.current_correlation()
            await asyncio.sleep(0)
            assert obs.current_correlation() == before
            return before
    with obs.use_client(client):
        a, b = await asyncio.gather(work("a", "ca"), work("b", "cb"))
    assert a != b and obs.current_correlation() is None


def test_content_capture_requires_explicit_opt_in_and_redacts_credentials():
    obs = module()
    safe = obs.payload_view({"messages": [{"content": "business-private"}], "api_key": "KEY"})
    assert "business-private" not in json.dumps(safe)
    capture = obs.payload_view(
        {"messages": [{"content": "phone 13800138000 Bearer secret-token"}],
         "api_key": "secret-key", "Authorization": "Bearer abc"}, capture=True)
    text = json.dumps(capture)
    assert all(v not in text for v in ("13800138000", "secret-token", "secret-key", "Bearer abc"))


def test_environment_is_fail_closed_and_never_uses_an_implicit_cloud_project(monkeypatch):
    obs = module()
    for key in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL",
                "ANLAN_LANGFUSE_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    assert obs.configure_from_env()["status"] == "disabled"
    monkeypatch.setenv("ANLAN_LANGFUSE_ENABLED", "true")
    assert obs.configure_from_env()["status"] == "configuration_missing"
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://cloud.langfuse.com")
    assert obs.configure_from_env()["status"] == "configuration_invalid"


@pytest.mark.postgres
def test_conversation_trace_covers_routing_context_and_does_not_duplicate_on_replay(dsn):  # noqa: F811
    from test_conversation_service import service, unique
    from test_events import OWNER
    from test_events_postgres import run

    obs = module()
    async def scenario():
        client = Client()
        subject, _, _ = service(dsn)
        c = await subject.create(OWNER, request_id=unique("lf"))
        args = dict(identity=OWNER, conversation_id=c["conversation_id"],
                    request_id="msg", expected_revision=c["revision"], text="你好 PRIVATE")
        with obs.use_client(client):
            first = await subject.message(**args)
            assert await subject.message(**args) == first
        names = [e["name"] for e in client.events]
        assert names.count("conversation.request") == 1
        assert {"context.compaction", "context.assembly", "conversation.route"} <= set(names)
        assert "PRIVATE" not in json.dumps(client.events)
    run(scenario())


def test_real_sdk_exports_parent_child_relationships_with_private_payloads_absent():
    from langfuse import Langfuse
    from langfuse.span_filter import is_langfuse_span
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    obs = module()
    exporter = InMemorySpanExporter()
    client = Langfuse(public_key="pk-lf-test-memory", secret_key="sk-lf-fake",
                      base_url="https://cloud.langfuse.com", span_exporter=exporter,
                      tracer_provider=TracerProvider(), should_export_span=is_langfuse_span)
    with obs.use_client(client):
        with obs.request_trace("PRIVATE-TENANT", "PRIVATE-USER", "PRIVATE-CONV",
                               "PRIVATE-MESSAGE", "PRIVATE-BUSINESS"):
            obs.record_event("query.target", {"target_task_id": "PRIVATE-TASK"})
            with obs.observation("model.call", as_type="generation",
                                 input=obs.payload_view("PRIVATE-PROMPT")) as span:
                span.update(usage_details={"input": 7, "output": 3, "total": 10})
    client.flush()
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "conversation.request")
    children = [s for s in spans if s.name != "conversation.request"]
    assert len(children) == 2 and all(s.parent.span_id == root.context.span_id for s in children)
    assert all(s.context.trace_id == root.context.trace_id for s in children)
    assert all(any("session" in key for key in s.attributes) for s in spans)
    assert "PRIVATE" not in repr([dict(s.attributes) for s in spans])
    assert any("usage" in key for s in children for key in s.attributes)
    client.shutdown()


async def test_gateway_cancellation_propagates_and_keeps_reserved_audit():
    obs = module()
    ledger = FakeLedger()
    async def cancel(request):
        raise asyncio.CancelledError()
    async with httpx.AsyncClient(transport=httpx.MockTransport(cancel)) as http:
        gateway = ModelGateway(ModelConfig(api_key="fake"), http, ledger)
        with obs.use_client(Client()), pytest.raises(asyncio.CancelledError):
            await gateway.call({"model": "deepseek-flash"}, lambda x: x, "cancel")
    assert len(ledger.reserved) == 1 and not ledger.finished


def test_invalid_base_url_does_not_break_startup(monkeypatch):
    obs = module()
    monkeypatch.setenv("ANLAN_LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://[")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-fake")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-fake")
    assert obs.configure_from_env()["status"] == "configuration_invalid"


def test_sdk_transports_ignore_inherited_proxy_settings(monkeypatch):
    import langfuse

    obs = module()
    captured = {}
    def factory(**kw):
        captured.update(kw)
        return Client()
    monkeypatch.setattr(langfuse, "Langfuse", factory)
    monkeypatch.setenv("ANLAN_LANGFUSE_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-fake")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-fake")
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:1")
    assert obs.configure_from_env()["status"] == "configured"
    assert captured.get("httpx_client") is not None
    assert captured["httpx_client"]._trust_env is False
    assert captured.get("span_exporter") is not None
    assert all(not c.trust_env for c in obs._transports if hasattr(c, "trust_env"))
    obs.shutdown()
