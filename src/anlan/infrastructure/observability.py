"""Langfuse adapter with explicit configuration, bounded capture and isolated request context."""

import base64
import hashlib
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

_client = None
_transports = []
_status = {"backend": "langfuse", "status": "disabled"}
_override = ContextVar("anlan_langfuse_override", default=...)
_correlation = ContextVar("anlan_observation_correlation", default=None)
_CREDENTIAL = re.compile(r"key|secret|password|authorization|cookie|credential|token", re.I)


def identifier(value):
    return hashlib.sha256(str(value).encode()).hexdigest() if value is not None else None


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _redact(value):
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if _CREDENTIAL.search(str(k)) else _redact(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value[:100]]
    if isinstance(value, str):
        result = re.sub(r"(?i)Bearer\s+\S+|(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]+",
                        "[REDACTED]", value)
        result = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",
                        "[REDACTED]", result)
        for key in ("DEEPSEEK_API_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_PUBLIC_KEY"):
            secret = os.environ.get(key)
            if secret:
                result = result.replace(secret, "[REDACTED]")
        return result[:12000]
    return value


def payload_view(value, *, capture=None):
    """Fingerprint every payload, optionally include bounded redacted content."""
    encoded = (value if isinstance(value, str) else _json(value)).encode()
    result = {"sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded)}
    if capture is None:
        capture = os.environ.get("ANLAN_LANGFUSE_CAPTURE_CONTENT", "").lower() == "true"
    if capture:
        safe = _redact(value)
        result["content"] = safe if len(_json(safe).encode()) <= 16000 else "[CONTENT_TOO_LARGE]"
    return result


def _metadata(value):
    if isinstance(value, dict):
        return {str(k): identifier(v) if (str(k).endswith("_id") or str(k) == "id")
                and v is not None else
                _metadata(v) for k, v in value.items() if not _CREDENTIAL.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [_metadata(v) for v in value[:100]]
    return _redact(value)


class _Observation:
    def __init__(self, observation=None):
        self.observation = observation

    def update(self, **kw):
        if self.observation is None:
            return False
        try:
            self.observation.update(**kw)
            return True
        except Exception:
            _status["last_error"] = "observation_update_failed"
            return False


@contextmanager
def use_client(client):
    token = _override.set(client)
    try:
        yield
    finally:
        _override.reset(token)


def current_correlation():
    return _correlation.get()


@contextmanager
def observation(name, *, as_type="span", input=None, metadata=None, model=None):
    client = _client if _override.get() is ... else _override.get()
    manager = None
    wrapped = _Observation()
    if client:
        try:
            manager = client.start_as_current_observation(
                name=name, as_type=as_type, input=input,
                metadata={**(_correlation.get() or {}), **_metadata(metadata or {})},
                **({"model": model} if model else {}))
            wrapped = _Observation(manager.__enter__())
        except Exception:
            _status["last_error"] = "observation_start_failed"
            manager = None
    try:
        yield wrapped
    except BaseException as exc:
        # Keep business exception messages and stack frames out of SDK automatic recording.
        wrapped.update(level="ERROR", status_message=type(exc).__name__)
        raise
    finally:
        if manager:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                _status["last_error"] = "observation_end_failed"
                pass


@contextmanager
def request_trace(tenant, user, conversation, message, text):
    token = _correlation.set({
        "tenant_ref": identifier(tenant), "user_ref": identifier((tenant, user)),
        "conversation_ref": identifier((tenant, user, conversation)),
        "message_ref": identifier((tenant, user, conversation, message))})
    try:
        with observation("conversation.request", input=payload_view(text)) as root:
            propagation = None
            if root.observation is not None:
                try:
                    from langfuse import propagate_attributes

                    propagation = propagate_attributes(
                        session_id=_correlation.get()["conversation_ref"],
                        user_id=_correlation.get()["user_ref"], as_baggage=False)
                    propagation.__enter__()
                except Exception:
                    propagation = None
                    _status["last_error"] = "session_propagation_failed"
            try:
                yield root
            finally:
                if propagation:
                    try:
                        propagation.__exit__(None, None, None)
                    except Exception:
                        _status["last_error"] = "session_propagation_failed"
    finally:
        _correlation.reset(token)


def record_event(name, metadata):
    with observation(name, metadata=metadata) as span:
        return span.observation is not None


def configure_from_env():
    global _client, _status
    shutdown()
    _status = {"backend": "langfuse", "status": "disabled"}
    if os.environ.get("ANLAN_LANGFUSE_ENABLED", "").lower() != "true":
        return dict(_status)
    keys = [os.environ.get(k, "").strip() for k in (
        "LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")]
    if not all(keys):
        _status["status"] = "configuration_missing"
        return dict(_status)
    try:
        url = urlsplit(keys[0])
        valid = (url.scheme == "https" and url.hostname and not url.username
                 and not url.password and not url.query and not url.fragment
                 and url.path in {"", "/"})
    except ValueError:
        valid = False
    if not valid:
        _status["status"] = "configuration_invalid"
        return dict(_status)
    try:
        import httpx
        import requests
        from langfuse import Langfuse
        from langfuse.span_filter import is_langfuse_span
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        api = httpx.Client(trust_env=False, timeout=3, follow_redirects=False)
        session = requests.Session()
        session.trust_env = False
        _transports.extend((api, session))
        headers = {
            "Authorization": "Basic " + base64.b64encode(
                f"{keys[1]}:{keys[2]}".encode()).decode("ascii"),
            "x-langfuse-public-key": keys[1],
            "x-langfuse-sdk-name": "python",
            "x-langfuse-sdk-version": "5.3.0",
            "x-langfuse-ingestion-version": "4",
        }
        exporter = OTLPSpanExporter(
            endpoint=keys[0].rstrip("/") + "/api/public/otel/v1/traces",
            headers=headers, timeout=3, session=session)

        _client = Langfuse(base_url=keys[0].rstrip("/"), public_key=keys[1], secret_key=keys[2],
                           debug=False, timeout=3, flush_at=20, flush_interval=5,
                           environment="production", should_export_span=is_langfuse_span,
                           httpx_client=api, span_exporter=exporter)
        _status["status"] = "configured"
    except Exception:
        shutdown()
        _status["status"] = "initialization_failed"
    return dict(_status)


def status():
    return dict(_status)


def shutdown():
    global _client
    client, _client = _client, None
    if client:
        try:
            client.shutdown()
        except Exception:
            pass
    while _transports:
        try:
            _transports.pop().close()
        except Exception:
            pass
