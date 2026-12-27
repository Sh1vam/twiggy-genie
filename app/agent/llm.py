"""Minimal OpenAI-compatible chat-completions client with streaming + tool calls.

Works with any endpoint that speaks that dialect (Groq, OpenRouter, Gemini's OpenAI-compat layer, OpenAI, vLLM, Ollama...).
Configure with LLM_PROVIDER / LLM_BASE_URL / LLM_API_KEY / LLM_MODEL.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from typing import AsyncIterator

import httpx

from ..config import settings


class LLMError(Exception):
    pass


class _HTTPFail(Exception):
    def __init__(self, status: int, body: str, headers):
        self.status, self.body, self.headers = status, body, headers


class _Overloaded(Exception):
    """This model is rate-limited or down for longer than it is worth waiting: try the next one."""


OPTIONAL_PARAMS = ("reasoning_effort", "include_reasoning", "max_completion_tokens")


def _wire(messages: list[dict]) -> list[dict]:
    """Drop fields that are ours, not the API's (some providers reject unknown keys on tool messages)."""
    return [{k: v for k, v in m.items() if not (m["role"] == "tool" and k == "name")} for m in messages]


def _args(raw: str) -> dict:
    if not raw or not raw.strip():
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {"_raw": raw}
    except json.JSONDecodeError:
        return {"_raw": raw[:500]}


class LLMClient:
    def __init__(self, base_url: str, api_key: str, model: str, *, stream: bool = True, timeout: float = 60.0, temperature: float = 0.2,
                 fallback_model: str = "", provider: str = "custom"):
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model
        self.stream_enabled, self.timeout, self.temperature = stream, timeout, temperature
        self.fallback_model, self.provider = fallback_model, provider

    @classmethod
    def from_settings(cls) -> "LLMClient":
        if not settings.llm_configured:
            raise LLMError("LLM is not configured: set LLM_PROVIDER (groq|openrouter|gemini|openai) or LLM_BASE_URL, plus LLM_API_KEY and LLM_MODEL.")
        return cls(settings.llm_base_url, settings.llm_api_key, settings.llm_model, stream=settings.llm_stream,
                   fallback_model=settings.llm_fallback_model, provider=settings.llm_provider)

    def _payload(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        payload = {"model": model, "messages": _wire(messages), "temperature": self.temperature}
        if tools:
            payload["tools"], payload["tool_choice"] = tools, "auto"
        if self.provider == "groq":
            payload["max_completion_tokens"] = settings.llm_max_tokens
            if model.startswith("openai/gpt-oss") and settings.llm_reasoning_effort:
                payload["reasoning_effort"] = settings.llm_reasoning_effort
                payload["include_reasoning"] = False
        return payload

    async def stream(self, messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        """Yields {"type":"text","delta"} | {"type":"tool_calls","calls":[{id,name,args}]} | {"type":"usage",...,"model"}."""
        models = [self.model] + ([self.fallback_model] if self.fallback_model and self.fallback_model != self.model else [])
        for i, model in enumerate(models):
            try:
                async for ev in self._stream_model(model, messages, tools):
                    yield ev
                return
            except _Overloaded as e:
                if i == len(models) - 1:
                    raise LLMError(f"The language model is busy right now ({e}). Please try again in a minute.") from None

    async def _stream_model(self, model: str, messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        payload = self._payload(model, messages, tools)
        url, headers = f"{self.base_url}/chat/completions", {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        attempt, include_usage, yielded = 0, True, False
        while True:
            attempt += 1
            p = dict(payload)
            if self.stream_enabled:
                p["stream"] = True
                if include_usage:
                    p["stream_options"] = {"include_usage": True}
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as http:
                    if self.stream_enabled:
                        async with http.stream("POST", url, json=p, headers=headers) as r:
                            if r.status_code >= 400:
                                raise _HTTPFail(r.status_code, (await r.aread()).decode(errors="replace"), r.headers)
                            async for ev in self._parse_stream(r):
                                yielded = True
                                yield {**ev, "model": model} if ev["type"] == "usage" else ev
                    else:
                        r = await http.post(url, json=p, headers=headers)
                        if r.status_code >= 400:
                            raise _HTTPFail(r.status_code, r.text, r.headers)
                        for ev in self._parse_full(r.json()):
                            yielded = True
                            yield {**ev, "model": model} if ev["type"] == "usage" else ev
                return
            except _HTTPFail as e:
                if yielded:
                    raise LLMError(f"LLM stream failed mid-way: HTTP {e.status}") from None
                if e.status == 400 and "stream_options" in e.body and include_usage:
                    include_usage = False
                    continue
                if e.status == 400 and any(k in e.body for k in OPTIONAL_PARAMS if k in payload):
                    for k in OPTIONAL_PARAMS:             # a tuning knob this provider/model rejects must not stop the agent
                        payload.pop(k, None)
                    continue
                if e.status in (429, 498, 500, 502, 503, 504):
                    try:
                        wait = float(e.headers.get("retry-after", 0) or 0)
                    except ValueError:
                        wait = 0.0
                    if attempt <= settings.llm_max_retries and wait <= settings.llm_max_wait_s:
                        await asyncio.sleep(wait or 2.0 * attempt)      # free tiers say how long to back off
                        continue
                    raise _Overloaded(f"HTTP {e.status}") from None
                if e.status == 400 and ("tool" in e.body.lower() or "function" in e.body.lower()) and attempt <= 2:
                    payload["temperature"] = 0.0          # providers occasionally emit malformed tool JSON; retry cooler
                    continue
                raise LLMError(f"LLM HTTP {e.status}: {e.body[:300]}") from None
            except (httpx.TimeoutException, httpx.TransportError) as e:
                if not yielded and attempt <= 2:
                    continue
                if not yielded:
                    raise _Overloaded(type(e).__name__) from None
                raise LLMError(f"LLM connection problem: {type(e).__name__}") from None

    async def _parse_stream(self, r: httpx.Response) -> AsyncIterator[dict]:
        calls: dict[int, dict] = {}
        usage = None
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage"):
                usage = chunk.get("usage") or chunk["x_groq"]["usage"]
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                if delta.get("content"):
                    yield {"type": "text", "delta": delta["content"]}
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index")
                    fn = tc.get("function") or {}
                    if idx is None:
                        idx = len(calls) if fn.get("name") else max(calls, default=0)
                    slot = calls.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    if fn.get("name") and not slot["name"]:
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["args"] += fn["arguments"]
        if calls:
            yield {"type": "tool_calls", "calls": [{"id": c["id"] or f"call_{uuid.uuid4().hex[:10]}", "name": c["name"], "args": _args(c["args"])}
                                                   for _, c in sorted(calls.items()) if c["name"]]}
        if usage:
            yield {"type": "usage", "prompt_tokens": usage.get("prompt_tokens", 0), "completion_tokens": usage.get("completion_tokens", 0)}

    def _parse_full(self, body: dict):
        ch = (body.get("choices") or [{}])[0].get("message") or {}
        if ch.get("content"):
            yield {"type": "text", "delta": ch["content"]}
        if ch.get("tool_calls"):
            yield {"type": "tool_calls", "calls": [{"id": t.get("id") or f"call_{uuid.uuid4().hex[:10]}", "name": t["function"]["name"],
                                                    "args": _args(t["function"].get("arguments", ""))} for t in ch["tool_calls"]]}
        u = body.get("usage") or {}
        if u:
            yield {"type": "usage", "prompt_tokens": u.get("prompt_tokens", 0), "completion_tokens": u.get("completion_tokens", 0)}


def cost_usd(prompt_tokens: int, completion_tokens: int) -> float:
    return round(prompt_tokens / 1e6 * settings.llm_price_in + completion_tokens / 1e6 * settings.llm_price_out, 6)
