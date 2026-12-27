"""Conversation persistence behind a tiny interface so the same runtime runs in the server (DB) and in evals/tests (memory)."""
from __future__ import annotations

import asyncio
import copy

from sqlalchemy import select

from ..db import SessionLocal
from ..models import ChatMessage, Conversation, utcnow


def new_state() -> dict:
    return {"turn": 0, "pending": None, "seen": [], "last_order_id": None, "scratch": {}}


class MemoryStore:
    def __init__(self):
        self.state, self.messages, self.ui = new_state(), [], []

    async def load(self):
        return copy.deepcopy(self.state), copy.deepcopy(self.messages)

    async def save(self, state: dict, messages: list[dict], trace: list[dict]):
        self.state = copy.deepcopy(state)
        self.messages += copy.deepcopy(messages)
        self.ui.append({"messages": copy.deepcopy(messages), "trace": trace})

    async def reset(self):
        self.state, self.messages, self.ui = new_state(), [], []


class DbStore:
    def __init__(self, user_id: str):
        self.user_id = user_id

    def _conv(self, db):
        c = db.scalar(select(Conversation).where(Conversation.user_id == self.user_id).order_by(Conversation.created_at.desc()).limit(1))
        if c is None:
            c = Conversation(user_id=self.user_id, state=new_state())
            db.add(c)
            db.commit()
        return c

    def _load(self):
        with SessionLocal() as db:
            c = self._conv(db)
            rows = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == c.id).order_by(ChatMessage.id)).all()
            msgs = []
            for m in rows:
                d = {"role": m.role, "content": m.content}
                if m.tool_calls:
                    d["tool_calls"] = m.tool_calls
                if m.tool_call_id:
                    d["tool_call_id"], d["name"] = m.tool_call_id, m.name
                msgs.append(d)
            return {**new_state(), **(c.state or {})}, msgs

    def _save(self, state, messages, trace):
        with SessionLocal() as db:
            c = self._conv(db)
            last_assistant = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=None)
            for i, m in enumerate(messages):
                db.add(ChatMessage(conversation_id=c.id, role=m["role"], content=m.get("content") or "", tool_calls=m.get("tool_calls"),
                                   tool_call_id=m.get("tool_call_id"), name=m.get("name"), meta={"trace": trace} if i == last_assistant else {}))
            c.state, c.updated_at = dict(state), utcnow()
            db.commit()

    def _reset(self):
        with SessionLocal() as db:
            db.add(Conversation(user_id=self.user_id, state=new_state()))
            db.commit()

    async def load(self):
        return await asyncio.to_thread(self._load)

    async def save(self, state, messages, trace):
        await asyncio.to_thread(self._save, state, messages, trace)

    async def reset(self):
        await asyncio.to_thread(self._reset)

    def history_for_ui(self, limit: int = 200) -> list[dict]:
        with SessionLocal() as db:
            c = self._conv(db)
            rows = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == c.id, ChatMessage.role.in_(["user", "assistant"]))
                              .order_by(ChatMessage.id.desc()).limit(limit)).all()
            out = [{"role": m.role, "text": m.content, "trace": (m.meta or {}).get("trace", [])} for m in reversed(rows) if (m.content or "").strip()]
            return out
