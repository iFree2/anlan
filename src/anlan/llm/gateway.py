"""固定供应商HTTP边界：有界输入输出，预占先于请求，无重试。"""

import asyncio
import json

import httpx

from anlan.infrastructure.observability import identifier, observation, payload_view
from anlan.llm.contracts import AnalysisFailure


class ModelGateway:
    def __init__(self, config, client: httpx.AsyncClient, ledger, *, work_package="P2-WP02"):
        self.config = config
        self.client = client
        self.ledger = ledger
        self.work_package = work_package
        self.requests_used = 0
        self.last_attempt_id = None
        self.last_output_diagnostic = None

    async def call(self, payload: dict, parse, run_id: str):
        with observation("model.call", as_type="generation", model=self.config.model,
                         input=payload_view(payload),
                         metadata={"run_ref": identifier(run_id),
                                   "work_package": self.work_package}) as generation:
            try:
                result, usage, attempt = await self._call(payload, parse, run_id, generation)
            except AnalysisFailure as exc:
                generation.update(level="ERROR", status_message=exc.category,
                                  metadata={"attempt_ref": identifier(self.last_attempt_id)})
                raise
            details = {dest: usage[src] for src, dest in (
                ("prompt_tokens", "input"), ("completion_tokens", "output"),
                ("total_tokens", "total")) if usage and usage.get(src) is not None}
            generation.update(usage_details=details,
                              metadata={"attempt_ref": identifier(attempt)})
            return result, usage, attempt

    async def _call(self, payload, parse, run_id, generation):
        self.last_attempt_id = None
        self.last_output_diagnostic = None
        if self.config.model != "deepseek-flash":
            raise AnalysisFailure("model_not_authorized")
        if len(json.dumps(payload, ensure_ascii=False).encode()) > 32768:
            raise AnalysisFailure("input_too_large")
        if self.requests_used >= self.config.max_requests:
            raise AnalysisFailure("budget_exceeded")
        try:
            attempt = await self.ledger.reserve(self.work_package, run_id)
        except Exception as exc:
            category = "budget_exceeded" if type(exc).__name__ == "BudgetExceeded" \
                else "budget_unavailable"
            raise AnalysisFailure(category) from None
        self.last_attempt_id = attempt
        self.requests_used += 1
        usage = None
        try:
            async with asyncio.timeout(self.config.timeout_seconds):
                async with self.client.stream(
                    "POST", "https://api.deepseek.com/chat/completions",
                    headers={"Authorization": f"Bearer {self.config.api_key.get_secret_value()}"},
                    json=payload, timeout=self.config.timeout_seconds,
                ) as response:
                    if response.status_code != 200:
                        category = {429: "model_rate_limited", 401: "model_unauthorized",
                                    403: "model_unauthorized"}.get(
                                        response.status_code, "model_unavailable")
                        raise AnalysisFailure(category)
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 65536:
                            self.last_output_diagnostic = "response_too_large"
                            raise AnalysisFailure("invalid_output")
                try:
                    envelope = json.loads(content)
                except (ValueError, RecursionError):
                    self.last_output_diagnostic = "outer_json_invalid"
                    raise
                if not isinstance(envelope, dict):
                    self.last_output_diagnostic = "invalid_envelope"
                    raise AnalysisFailure("invalid_output")
                raw_usage = envelope.get("usage")
                generation.update(output=payload_view(envelope.get("choices", [])))
                if isinstance(raw_usage, dict):
                    usage = {name: value if type(value := raw_usage.get(name)) is int
                             and value >= 0 else None for name in (
                                 "prompt_tokens", "completion_tokens", "total_tokens")}
                parsed = parse(envelope)
        except asyncio.CancelledError:
            # 不退款；退出可能发生在供应商已处理之后。reserved仍计入累计。
            raise
        except (TimeoutError, httpx.TimeoutException):
            return await self._failed(attempt, "model_timeout", usage)
        except httpx.HTTPError:
            return await self._failed(attempt, "model_unavailable", usage)
        except AnalysisFailure as exc:
            return await self._failed(attempt, exc.category, usage)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            return await self._failed(attempt, "invalid_output", usage)
        try:
            await self.ledger.finish(attempt, "succeeded", usage=usage)
        except Exception:
            raise AnalysisFailure("budget_write_failed", usage=usage) from None
        return parsed, usage, attempt

    async def _failed(self, attempt, category, usage):
        try:
            await self.ledger.finish(attempt, "failed", usage=usage, error=category)
        except Exception:
            raise AnalysisFailure("budget_write_failed", usage=usage) from None
        raise AnalysisFailure(category, usage=usage) from None
