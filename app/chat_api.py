"""Genie chat endpoints: a streaming (SSE) agent turn, history, and reset."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .agent.llm import LLMError
from .agent.mcp_bridge import Toolbox
from .agent.planners import LLMPlanner, make_planner
from .agent.rules import RulesPlanner
from .agent.runtime import GenieRuntime
from .agent.stores import DbStore
from .services.memory import DbMemory
from .api import bearer_token, current_user, sse, stream_user
from .config import settings
from .models import User

router = APIRouter(prefix="/api/chat")
_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)   # one agent turn at a time per user (conversation state is sequential)


class ChatIn(BaseModel):
    message: str = Field("", max_length=2000)
    approve: Optional[str] = Field(None, max_length=80, description="confirmation_id of the preview card whose button the user clicked")
    mode: Literal["auto", "llm", "rules"] = "auto"


@router.post("/stream")
async def chat_stream(body: ChatIn, request: Request, user: User = Depends(stream_user)):
    token, uid = bearer_token(request), user.id
    url = settings.genie_mcp_url
    target = None if url else request.app        # no URL: send the MCP requests to this app, in-process

    async def gen():
        async with _locks[uid]:
            try:
                planner = make_planner(body.mode)
            except LLMError as e:
                yield sse("error", {"type": "error", "message": str(e)})
                yield sse("done", {"type": "done"})
                return
            try:
                async with Toolbox(url, token, app=target) as tb:
                    fallback = RulesPlanner() if isinstance(planner, LLMPlanner) and settings.rules_fallback else None
                    rt = GenieRuntime(tb, planner, DbStore(uid), fallback=fallback, memory=DbMemory(uid))
                    async for ev in rt.handle(body.message, approve=body.approve):
                        yield sse(ev["type"], ev)
            except Exception as e:
                yield sse("error", {"type": "error", "message": f"Genie could not reach the Twiggy tools ({type(e).__name__})."})
                yield sse("done", {"type": "done"})
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/history")
async def history(user: User = Depends(current_user)):
    return {"messages": await asyncio.to_thread(DbStore(user.id).history_for_ui)}


@router.post("/reset")
async def reset(user: User = Depends(current_user)):
    await DbStore(user.id).reset()
    return {"ok": True}
