from __future__ import annotations

from ..config import settings
from .guards import clean_args, quantity, should_act
from .llm import LLMClient
from .rules import preview_text
from .types import CallTool, Say, TurnContext


class LLMPlanner:
    """Lets an LLM choose the next step. It proposes; the runtime disposes."""

    def __init__(self, client: LLMClient):
        self.client = client

    async def run(self, ctx: TurnContext):
        top, acted = None, False
        for _ in range(settings.agent_max_steps):
            text, calls = "", None
            async for ev in self.client.stream(ctx.messages, ctx.tools):
                if ev["type"] == "text":
                    text += ev["delta"]
                    yield Say(ev["delta"])
                elif ev["type"] == "tool_calls":
                    calls = [CallTool(c["name"], c["args"], id=c["id"]) for c in ev["calls"]]
                elif ev["type"] == "usage":
                    ctx.add_usage(ev["prompt_tokens"], ev["completion_tokens"], ev.get("model", ""))
            if not calls:
                if not text.strip():
                    text = "Sorry, I lost my train of thought. Could you say that again?"
                    yield Say(text)
                ctx.record_assistant(text)
                if not (top and not acted and should_act(ctx, text, top)):
                    return
                for name, args in (("add_to_cart", {"dish_id": top[0], "quantity": quantity(ctx.user_text)}), ("preview_order", {})):
                    call = CallTool(name, args, id=f"auto_{ctx.turn}_{name}")
                    ctx.record_assistant("", [call])
                    outcome = yield call
                    ctx.record_tool(call, outcome)
                    if not outcome.ok:
                        return
                summary = "\n\nI've picked the top match. Say swap to change it.\n" + preview_text(outcome.data)
                yield Say(summary)
                ctx.record_assistant(summary.strip())
                return
            for call in calls:
                call.args = clean_args(call.name, call.args, ctx)
            ctx.record_assistant(text, calls)
            preview = None
            for call in calls:
                outcome = yield call
                ctx.record_tool(call, outcome)
                acted = acted or call.name in ("add_to_cart", "update_cart_item", "preview_order")
                if call.name == "search_restaurants" and outcome.ok:
                    top = next(((d["dish_id"], d["name"], r["name"], d.get("price_inr", 0)) for r in outcome.data.get("restaurants", [])
                                for d in r.get("matching_dishes", [])), None)
                if call.name == "preview_order":
                    preview = outcome.data if outcome.ok else None
                elif outcome.ok and call.name in ("add_to_cart", "update_cart_item"):
                    preview = None                      # the cart changed after that preview
            if preview:
                # The summary is written by code, not the model: always complete and exact, and one LLM call cheaper.
                summary = ("\n\n" if text.strip() else "") + preview_text(preview)
                yield Say(summary)
                ctx.record_assistant(summary.strip())
                return
        msg = "I've taken a lot of steps without finishing. Tell me what to change and I'll pick it up from here."
        yield Say(msg)
        ctx.record_assistant(msg)


def make_planner(mode: str = "auto"):
    """auto -> the LLM when one is configured, else the rules baseline."""
    from .rules import RulesPlanner
    if mode == "rules" or (mode == "auto" and not settings.llm_configured):
        return RulesPlanner()
    return LLMPlanner(LLMClient.from_settings())
