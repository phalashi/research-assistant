from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from app.core.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass(frozen=True, slots=True)
class LLMResponse:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_assistant_message: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    latency_ms: int = 0
    tokens_in: int | None = None
    tokens_out: int | None = None
    used_fallback: bool = False
    rate_limit_retries: int = 0


class LLMClient(Protocol):
    """Provider-agnostic tool-calling LLM interface."""

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | dict[str, Any] = "auto",
    ) -> LLMResponse: ...


class AsyncTokenBucket:
    """Simple async RPM rate limiter to stay within free-tier provider limits."""

    def __init__(self, rpm: int) -> None:
        self._interval = 60.0 / max(1, rpm) if rpm > 0 else 0.0
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    async def acquire(self) -> None:
        if self._interval <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                await asyncio.sleep(self._next_allowed - now)
                now = time.monotonic()
            self._next_allowed = now + self._interval


_RETRY_IN_RE = re.compile(r"try again in\s+(\d+(?:\.\d+)?)\s*(ms|s)\b", re.IGNORECASE)


def _recover_submit_from_tool_use_failed(
    resp_text: str,
    tools: list[dict[str, Any]],
) -> ToolCall | None:
    """Recover a valid submit_final_answer payload from Groq's Harmony 'commentary' glitch."""
    allowed_names = {
        str(t.get("function", {}).get("name", "")) for t in tools if isinstance(t, dict)
    }
    if "submit_final_answer" not in allowed_names:
        return None
    try:
        err_obj = json.loads(resp_text)
        failed_gen = err_obj.get("error", {}).get("failed_generation")
        if not isinstance(failed_gen, str):
            return None
        parsed = json.loads(failed_gen)
        if not isinstance(parsed, dict):
            return None
        args = parsed.get("arguments")
        if isinstance(args, str):
            args = json.loads(args)
        if isinstance(args, dict) and "summary" in args and "claims" in args:
            raw_str = json.dumps(args)
            return ToolCall(
                call_id=f"call_recovered_{int(time.time() * 1000)}",
                name="submit_final_answer",
                arguments=args,
                raw_arguments=raw_str,
            )
    except (ValueError, TypeError):
        return None
    return None


def _parse_tool_arguments(raw_args: Any) -> tuple[dict[str, Any], str]:
    if isinstance(raw_args, dict):
        return raw_args, json.dumps(raw_args)
    raw_str = str(raw_args or "{}").strip()
    if not raw_str:
        return {}, "{}"
    try:
        parsed = json.loads(raw_str)
        if isinstance(parsed, dict):
            return parsed, raw_str
        return {"value": parsed}, raw_str
    except json.JSONDecodeError:
        # Attempt simple recovery if extra text wraps a JSON object.
        start = raw_str.find("{")
        end = raw_str.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(raw_str[start : end + 1])
                if isinstance(parsed, dict):
                    return parsed, raw_str
            except json.JSONDecodeError:
                pass
        return {"_parse_error": f"Invalid JSON arguments: {raw_str[:200]}"}, raw_str


class OpenAICompatLLMClient:
    """Raw-httpx OpenAI-compatible tool-calling client (Groq, Gemini, OpenRouter, Ollama)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        fallback_base_url: str | None = None,
        fallback_api_key: str | None = None,
        fallback_model: str | None = None,
        rpm_limit: int = 10,
        timeout_sec: float = 45.0,
        max_retries: int = 5,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._fallback_base_url = fallback_base_url.rstrip("/") if fallback_base_url else None
        self._fallback_api_key = fallback_api_key
        self._fallback_model = fallback_model
        self._limiter = AsyncTokenBucket(rpm_limit)
        self._timeout_sec = timeout_sec
        self._max_retries = max_retries
        self._external_client = http_client

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> OpenAICompatLLMClient:
        return cls(
            base_url=settings.LLM_BASE_URL,
            api_key=settings.LLM_API_KEY or "",
            model=settings.LLM_MODEL,
            fallback_base_url=settings.LLM_FALLBACK_BASE_URL or None,
            fallback_api_key=settings.LLM_FALLBACK_API_KEY or None,
            fallback_model=settings.LLM_FALLBACK_MODEL or None,
            rpm_limit=settings.LLM_RPM_LIMIT,
            http_client=http_client,
        )

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def has_fallback(self) -> bool:
        return bool(self._fallback_base_url and self._fallback_api_key and self._fallback_model)

    async def _post_completion(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | dict[str, Any],
        used_fallback: bool,
        allow_fast_failover: bool = False,
        on_rate_limit: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
            raise RuntimeError(f"LLM_API_KEY is not configured for provider endpoint {base_url}.")

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        url = f"{base_url}/chat/completions"
        rate_limit_retries = 0
        last_error: Exception | None = None

        async def _send(client: httpx.AsyncClient) -> LLMResponse:
            nonlocal rate_limit_retries, last_error
            req_payload = dict(payload)
            for attempt in range(self._max_retries + 1):
                await self._limiter.acquire()
                t0 = time.perf_counter()
                try:
                    resp = await client.post(url, headers=headers, json=req_payload)
                except httpx.HTTPError as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await asyncio.sleep(min(2.0 * (attempt + 1), 6.0))
                        continue
                    raise RuntimeError(f"LLM HTTP request failed: {exc}") from exc

                latency_ms = int((time.perf_counter() - t0) * 1000)
                if resp.status_code in {413, 429} or resp.status_code >= 500:
                    last_error = RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:300]}")
                    if resp.status_code in {413, 429}:
                        rate_limit_retries += 1
                    retry_after = resp.headers.get("retry-after")
                    delay = 1.5 * (2**attempt)
                    if retry_after:
                        try:
                            delay = min(float(retry_after), 20.0)
                        except ValueError:
                            pass
                    else:
                        m = _RETRY_IN_RE.search(resp.text)
                        if m:
                            raw_val = float(m.group(1))
                            secs = raw_val / 1000.0 if m.group(2).lower() == "ms" else raw_val
                            delay = min(max(secs + 1.0, 1.5), 25.0)

                    # Fail over immediately instead of sleeping through a long TPM backoff.
                    if allow_fast_failover and (
                        resp.status_code == 413 or delay > 5.0 or attempt >= 1
                    ):
                        if on_rate_limit is not None:
                            await on_rate_limit(
                                {
                                    "action": "failover",
                                    "model": model,
                                    "fallback_model": self._fallback_model,
                                    "status_code": resp.status_code,
                                    "retry_after_sec": round(delay, 1),
                                }
                            )
                        raise last_error

                    if attempt < self._max_retries and resp.status_code != 413:
                        if on_rate_limit is not None:
                            await on_rate_limit(
                                {
                                    "action": "retry",
                                    "model": model,
                                    "attempt": attempt + 1,
                                    "status_code": resp.status_code,
                                    "retry_after_sec": round(delay, 1),
                                }
                            )
                        await asyncio.sleep(delay)
                        continue
                    raise last_error

                if resp.status_code >= 400:
                    # Handle Groq/gpt-oss Harmony `tool_use_failed` glitches cleanly.
                    if resp.status_code == 400 and "tool_use_failed" in resp.text:
                        recovered = _recover_submit_from_tool_use_failed(resp.text, tools)
                        if recovered is not None:
                            return LLMResponse(
                                content="",
                                tool_calls=[recovered],
                                raw_assistant_message={
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": recovered.call_id,
                                            "type": "function",
                                            "function": {
                                                "name": recovered.name,
                                                "arguments": recovered.raw_arguments,
                                            },
                                        }
                                    ],
                                },
                                model=model,
                                latency_ms=latency_ms,
                                used_fallback=used_fallback,
                                rate_limit_retries=rate_limit_retries,
                            )
                        last_error = RuntimeError(
                            f"LLM HTTP 400 tool_use_failed: {resp.text[:300]}"
                        )
                        if attempt < self._max_retries:
                            declared = ", ".join(
                                str(t.get("function", {}).get("name", ""))
                                for t in tools
                                if isinstance(t, dict)
                            )
                            retry_msgs = [
                                *messages,
                                {
                                    "role": "user",
                                    "content": (
                                        "Your previous tool call used an invalid tool name or "
                                        f"format. Call ONLY one of these exact tools: {declared}."
                                    ),
                                },
                            ]
                            req_payload = {**req_payload, "messages": retry_msgs}
                            await asyncio.sleep(0.5)
                            continue
                    raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:400]}")

                data = resp.json()
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                content = str(msg.get("content") or "")
                raw_calls = msg.get("tool_calls") or []
                parsed_calls: list[ToolCall] = []
                clean_tool_calls: list[dict[str, Any]] = []

                for idx, tc in enumerate(raw_calls):
                    fn = tc.get("function") or {}
                    call_id = str(tc.get("id") or f"call_{idx}_{int(time.time() * 1000)}")
                    name = str(fn.get("name") or "").strip()
                    args_dict, raw_args_str = _parse_tool_arguments(fn.get("arguments"))
                    parsed_calls.append(
                        ToolCall(
                            call_id=call_id,
                            name=name,
                            arguments=args_dict,
                            raw_arguments=raw_args_str,
                        )
                    )
                    clean_tool_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": raw_args_str},
                        }
                    )

                # Build a strictly OpenAI-valid assistant message for conversation history.
                assistant_msg: dict[str, Any] = {"role": "assistant", "content": content or None}
                if clean_tool_calls:
                    assistant_msg["tool_calls"] = clean_tool_calls

                usage = data.get("usage") or {}
                return LLMResponse(
                    content=content,
                    tool_calls=parsed_calls,
                    raw_assistant_message=assistant_msg,
                    model=str(data.get("model") or model),
                    latency_ms=latency_ms,
                    tokens_in=usage.get("prompt_tokens"),
                    tokens_out=usage.get("completion_tokens"),
                    used_fallback=used_fallback,
                    rate_limit_retries=rate_limit_retries,
                )

            raise RuntimeError(f"LLM completion failed: {last_error}")

        if self._external_client is not None:
            return await _send(self._external_client)
        async with httpx.AsyncClient(timeout=self._timeout_sec) as own_client:
            return await _send(own_client)

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | dict[str, Any] = "auto",
        on_rate_limit: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        try:
            return await self._post_completion(
                base_url=self._base_url,
                api_key=self._api_key,
                model=self._model,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                used_fallback=False,
                allow_fast_failover=self.has_fallback,
                on_rate_limit=on_rate_limit,
            )
        except Exception as primary_exc:
            if self.has_fallback:
                assert self._fallback_base_url is not None
                assert self._fallback_api_key is not None
                assert self._fallback_model is not None
                logger.warning(
                    "Primary LLM failed (%s); falling back to %s (%s).",
                    primary_exc,
                    self._fallback_base_url,
                    self._fallback_model,
                )
                return await self._post_completion(
                    base_url=self._fallback_base_url,
                    api_key=self._fallback_api_key,
                    model=self._fallback_model,
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    used_fallback=True,
                    allow_fast_failover=False,
                    on_rate_limit=on_rate_limit,
                )
            raise
