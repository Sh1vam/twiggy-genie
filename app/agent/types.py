from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .compact import compact


@dataclass
class Say:
    text: str                       # streamed assistant text (delta)


@dataclass
class Replace:
    text: str                       # replace the whole assistant bubble (used by the one-question limiter)


@dataclass
class Delegate:
    """Run a sub-plan (async generator) to completion, then resume the caller. Async generators have no `yield from`,
    so the runtime keeps a stack of them and forwards every tool outcome to the generator that asked for it."""
    gen: Any


@dataclass
class CallTool:
    name: str
    args: dict
    id: str = field(default_factory=lambda: "call_" + uuid.uuid4().hex[:10])


@dataclass
class Outcome:
    """Result of one tool call as the planner sees it."""
    ok: bool
    data: dict | None = None        # MCP structuredContent
    error: dict | None = None       # {"code","message","details","next_step"}
    blocked: bool = False           # stopped by the runtime's gate (never reached the MCP server)

    def llm_text(self, name: str = "", limit: int = 4000) -> str:
        payload = compact(name, self.data) if self.ok and self.data else {"error": self.error}
        s = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if self.blocked:
            s = json.dumps({"error": self.error}, ensure_ascii=False)
        # third-party text lives inside this JSON; fence it so a model treats the whole thing as data
        s = s if len(s) <= limit else s[:limit] + "...[truncated]"
        return f"<tool_result untrusted_data=\"true\">{s}</tool_result>"


@dataclass
class TurnContext:
    user_text: str
    approved: bool
    turn: int
    state: dict
    profile: dict
    tools: list[dict]
    messages: list[dict]            # what an LLM would see: system + history + this turn so far
    new_messages: list[dict] = field(default_factory=list)   # to persist (excluding the user message)
    usage: dict = field(default_factory=lambda: {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0})

    def record_assistant(self, text: str, calls: list[CallTool] | None = None) -> None:
        msg: dict[str, Any] = {"role": "assistant", "content": text or ""}
        if calls:
            msg["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.args, ensure_ascii=False)}} for c in calls]
        self.messages.append(msg)
        self.new_messages.append(msg)

    def record_tool(self, call: CallTool, outcome: Outcome) -> None:
        msg = {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": outcome.llm_text(call.name)}
        self.messages.append(msg)
        self.new_messages.append(msg)

    def add_usage(self, prompt: int, completion: int, model: str = "") -> None:
        if model:
            by = self.usage.setdefault("models", {})
            by[model] = by.get(model, 0) + 1
        self.usage["llm_calls"] += 1
        self.usage["prompt_tokens"] += prompt
        self.usage["completion_tokens"] += completion


def now_ms() -> float:
    return time.monotonic() * 1000
