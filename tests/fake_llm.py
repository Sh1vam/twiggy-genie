"""A protocol-faithful stand-in for an OpenAI-compatible chat endpoint (NOT a model).

It validates what Genie sends (message ordering, tool-call ids, tool schemas), streams text and *fragmented* tool-call arguments
like real providers do, and follows a fixed little policy: search -> add -> preview. (Genie's code takes it from there.)
"""
import json
import re

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

LOG: list[dict] = []
FAIL_NEXT: list[int] = []          # status codes to return before behaving (for retry tests)
FAIL_BODY: list[str] = []          # optional error message to go with the next failure


def _bad(msg):
    return JSONResponse({"error": {"message": msg}}, status_code=400)


def _validate(body):
    msgs = body.get("messages") or []
    if not msgs or msgs[0]["role"] != "system":
        return "first message must be system"
    open_ids: set[str] = set()
    for m in msgs:
        if m["role"] == "tool":
            if m.get("tool_call_id") not in open_ids:
                return f"orphan tool message {m.get('tool_call_id')}"
            open_ids.discard(m["tool_call_id"])
        else:
            if open_ids:
                return f"missing tool results for {open_ids}"
            if m.get("tool_calls"):
                open_ids = {c["id"] for c in m["tool_calls"]}
                for c in m["tool_calls"]:
                    json.loads(c["function"]["arguments"])
    for t in body.get("tools") or []:
        p = t["function"]["parameters"]
        if t["type"] != "function" or p.get("type") != "object" or "$defs" in json.dumps(p) or "anyOf" in json.dumps(p):
            return f"bad tool schema for {t['function']['name']}"
    return None


def _result(msg):  # the JSON inside our <tool_result> fence
    return json.loads(re.sub(r"^<tool_result[^>]*>|</tool_result>$", "", msg["content"]))


def _decide(msgs):
    last = msgs[-1]
    if last["role"] == "user":
        return "", [("search_restaurants", {"query": "masala dosa"})]
    name = next(c["function"]["name"] for m in reversed(msgs) for c in m.get("tool_calls", []) if c["id"] == last["tool_call_id"])
    data = _result(last)
    if name == "search_restaurants":
        return "Adding it. ", [("add_to_cart", {"dish_id": data["restaurants"][0]["dishes"][0].split()[0], "quantity": 1})]
    if name == "add_to_cart":
        return "", [("preview_order", {})]
    return "Done.", []


async def completions(request: Request):
    body = await request.json()
    LOG.append(body)
    if FAIL_NEXT:
        code = FAIL_NEXT.pop(0)
        message = FAIL_BODY.pop(0) if FAIL_BODY else "stream_options is not supported" if code == 400 else "slow down"
        return JSONResponse({"error": {"message": message}}, status_code=code, headers={"retry-after": "0.05"})
    problem = _validate(body)
    if problem:
        return _bad(problem)
    text, calls = _decide(body["messages"])

    async def gen():
        def chunk(delta):
            return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]}) + "\n\n"
        for i in range(0, len(text), 7):
            yield chunk({"content": text[i:i + 7]})
        for n, (name, args) in enumerate(calls):
            raw = json.dumps(args)
            yield chunk({"tool_calls": [{"index": n, "id": f"call_{len(LOG)}_{n}", "type": "function", "function": {"name": name, "arguments": ""}}]})
            for i in range(0, len(raw), 5):
                yield chunk({"tool_calls": [{"index": n, "function": {"arguments": raw[i:i + 5]}}]})
        if body.get("stream_options", {}).get("include_usage"):
            yield "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 20}}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


async def healthz(_):
    return JSONResponse({"ok": True})

app = Starlette(routes=[Route("/v1/chat/completions", completions, methods=["POST"]), Route("/healthz", healthz)])
