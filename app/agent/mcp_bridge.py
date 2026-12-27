"""Genie is an ordinary MCP client of Twiggy's own /mcp endpoint: it sees exactly the tools (and guardrails) any other assistant sees.

Inside the web app the MCP requests are dispatched to the ASGI app in-process (same JSON-RPC over HTTP, same bearer auth,
no network hop). That works on serverless, where a function cannot call itself on 127.0.0.1. Evals use a real socket."""
from __future__ import annotations

import json
from typing import Any

import anyio
import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from .types import Outcome

IN_PROCESS_URL = "http://genie.internal/mcp"

# parameters only the runtime may set (the model never sees or controls them)
HIDDEN_ARGS = {"place_order": {"acknowledged_total_inr"}}


class Bearer(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def _simplify(schema: Any) -> Any:
    """Trim a pydantic JSON schema to the subset every OpenAI-compatible provider accepts."""
    if isinstance(schema, list):
        return [_simplify(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    if "anyOf" in schema:
        opts = [o for o in schema["anyOf"] if o.get("type") != "null"]
        if len(opts) == 1:
            merged = {**{k: v for k, v in schema.items() if k != "anyOf"}, **opts[0]}
            return _simplify(merged)
    out = {}
    for k, v in schema.items():
        if k in ("title", "default", "additionalProperties", "$schema", "examples"):
            continue
        out[k] = _simplify(v)
    return out


class Toolbox:
    def __init__(self, url: str, token: str, app=None):
        self.url, self.token, self.app = url, token, app     # app: dispatch to this ASGI app instead of the network
        self._client: Client | None = None
        self._http: httpx2.AsyncClient | None = None
        self.tools: list = []

    async def __aenter__(self) -> "Toolbox":
        if self.app is not None:
            self._http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), auth=Bearer(self.token), timeout=60)
            self._client = Client(streamable_http_client(IN_PROCESS_URL, http_client=self._http))
        else:
            self._client = Client(self.url, auth=Bearer(self.token))
        await self._client.__aenter__()
        self.tools = (await self._client.list_tools()).tools
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            if self._client:
                await self._client.__aexit__(*exc)
            if self._http:
                await self._http.aclose()
        except BaseException:   # closing a stateless HTTP client must never mask the real result
            pass

    @property
    def names(self) -> set[str]:
        return {t.name for t in self.tools}

    def openai_tools(self) -> list[dict]:
        out = []
        for t in self.tools:
            params = _simplify(t.input_schema)
            for hidden in HIDDEN_ARGS.get(t.name, ()):
                params.get("properties", {}).pop(hidden, None)
                if hidden in params.get("required", []):
                    params["required"].remove(hidden)
            out.append({"type": "function", "function": {"name": t.name, "description": t.description or "", "parameters": params}})
        return out

    async def call(self, name: str, args: dict, timeout: float = 30.0) -> Outcome:
        assert self._client is not None
        try:
            with anyio.fail_after(timeout):
                res = await self._client.call_tool(name, args)
        except TimeoutError:
            return Outcome(False, error={"code": "TIMEOUT", "message": f"{name} timed out"})
        except Exception as e:  # protocol-level failure (bad arguments rejected by the schema, transport error)
            return Outcome(False, error={"code": "TOOL_CALL_FAILED", "message": str(e)[:400]})
        if res.is_error:
            text = next((getattr(c, "text", "") for c in res.content), "")
            try:
                err = json.loads(text[text.index("{"):])["error"]
            except Exception:
                err = {"code": "TOOL_ERROR", "message": text[:400]}
            return Outcome(False, error=err)
        return Outcome(True, data=res.structured_content)
