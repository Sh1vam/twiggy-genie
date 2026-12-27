"""GenieRuntime: everything the model is NOT allowed to decide.

A planner (LLM or rules) proposes tool calls; this runtime is the only thing that executes them, and it refuses:
  * place_order without a preview the user was shown AND an explicit human approval after it (two for high-value/over-budget);
  * a confirmation_id that is not the latest preview's;
  * cancel_order unless the user's own message asks to cancel;
  * add_to_cart for dish ids never returned by a search/menu in this conversation (no invented or smuggled ids);
  * more than N tool calls in a turn.
It also places approved orders itself (the model is not even given place_order), fills `acknowledged_total_inr` (the model
cannot), guarantees the second-confirmation question is asked, enforces allergies the user mentions in chat on top of the
saved profile, and enforces "one question at a time". The MCP server enforces its own rules underneath, independently.
"""
from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from typing import AsyncIterator

from ..config import settings
from ..services import safety
from . import policy
from .compact import llm_tools
from .llm import LLMError, cost_usd
from .mcp_bridge import Toolbox
from .rules import why_twice
from .prompts import build_system
from .stores import new_state
from .types import CallTool, Delegate, Outcome, Replace, Say, TurnContext

log = logging.getLogger("twiggy.agent")
CART_TOOLS = {"add_to_cart", "update_cart_item", "clear_cart"}
HISTORY_TURNS, HISTORY_TOOL_CHARS = 4, 1200


def _err(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def trim_history(msgs: list[dict]) -> list[dict]:
    """The last few turns. Only the previous turn keeps its tool calls ("yes, that one" needs the ids); older ones keep
    what was said. The current cart is in the system prompt, so edits don't depend on old results."""
    turns: list[list[dict]] = []
    for m in msgs:
        if m["role"] == "user" or not turns:
            turns.append([])
        turns[-1].append(m)
    turns = turns[-HISTORY_TURNS:]
    out = []
    for i, turn in enumerate(turns):
        if i == len(turns) - 1:
            out += [{**m, "content": m["content"][:HISTORY_TOOL_CHARS]} if m["role"] == "tool" else m for m in turn]
        else:
            out += [{"role": m["role"], "content": m["content"][:500]} for m in turn if m["role"] in ("user", "assistant") and m.get("content")]
    return out


def summarize(name: str, o: Outcome) -> str:
    if not o.ok:
        return f"{'blocked' if o.blocked else 'error'}: {(o.error or {}).get('code', 'ERROR')}"
    d = o.data or {}
    try:
        if name == "search_restaurants":
            dishes = sum(len(r["matching_dishes"]) for r in d["restaurants"])
            return f"{len(d['restaurants'])} restaurants, {dishes} dishes" + (f", {d['hidden_by_profile']} hidden by your profile" if d.get("hidden_by_profile") else "")
        if name == "get_menu":
            return f"{d['name']}: {d['shown']} dishes" + (f", {len(d['not_available_for_you'])} hidden for you" if d["not_available_for_you"] else "")
        if name in ("add_to_cart", "update_cart_item", "clear_cart", "view_cart"):
            return f"cart: {d['item_count']} items, \u20b9{d['total_inr']}"
        if name == "preview_order":
            return f"preview \u20b9{d['total_inr']}, ETA {d['eta_min']} min" + (" - needs a second confirmation" if d["acknowledgement_required"] else "")
        if name == "place_order":
            return f"order {d['order_id']} placed, \u20b9{d['total_inr']}"
        if name in ("track_order", "cancel_order"):
            return f"{d['order_id']}: {d['status']}"
        if name == "get_profile":
            return f"{d['diet']}, avoids {', '.join(d['allergens']) or 'nothing'}"
    except (KeyError, TypeError):
        pass
    return "ok"


def reask_text(p: dict) -> str:
    return (f"Just to be sure: this order is \u20b9{p['total_inr']}, {why_twice(p.get('reasons', []), p.get('budget_inr', 0))}. "
            "Shall I place it? (yes/no)")


def _dishes(name: str, d: dict | None) -> list[dict]:
    """Every dish a tool result mentions, so the gate knows which ids are real and what is in them."""
    if not d:
        return []
    if name == "search_restaurants":
        return [x for r in d.get("restaurants", []) for x in r.get("matching_dishes", [])]
    if name == "get_menu":
        return d.get("dishes", [])
    if name == "get_profile":
        past = [d.get("usual"), d.get("last_order"), *(d.get("favourites") or [])]
        return [x for u in past if u for x in u.get("dishes", [])]
    if name == "track_order":
        return d.get("items", [])
    if name in CART_TOOLS or name == "view_cart":
        return d.get("items", [])
    return []


def _remember(state: dict, name: str, d: dict | None) -> None:
    seen, info = state.setdefault("seen", []), state.setdefault("dish_info", {})
    for x in _dishes(name, d):
        if x["dish_id"] not in seen:
            seen.append(x["dish_id"])
        if "allergens" in x:
            info[x["dish_id"]] = [x["name"], x["allergens"]]
    del seen[:-400]
    for k in list(info)[:-400]:
        del info[k]
    if d and (name in CART_TOOLS or name == "view_cart"):
        state["cart_items"] = [{"name": i["name"], "allergens": i.get("allergens", [])} for i in d.get("items", [])]


def _avoided(state: dict, name: str, allergens: list) -> str | None:
    """Why this dish breaks something the user said in chat ("no peanuts"), or None."""
    if not state.get("avoid"):
        return None
    hits = safety.check_dish("nonveg", state["avoid"], SimpleNamespace(name=name, allergens=allergens, diet_type="veg", jain_friendly=True))
    return f"{name} contains {', '.join(hits[0].allergens)}, which the user asked to avoid." if hits else None


class GenieRuntime:
    def __init__(self, toolbox: Toolbox, planner, store, *, max_tool_calls: int = 14, fallback=None, memory=None):
        self.memory = memory          # long-term notes about this user (services/memory.DbMemory), or None
        self.toolbox, self.planner, self.store, self.max_tool_calls = toolbox, planner, store, max_tool_calls
        self.fallback = fallback      # planner to use if the LLM is unavailable

    # ------------------------------------------------------------------ gate (before) and bookkeeping (after)
    def _gate(self, call: CallTool, ctx: TurnContext) -> dict | None:
        st, p = ctx.state, ctx.state.get("pending")
        if call.name not in self.toolbox.names:
            return _err("UNKNOWN_TOOL", f"'{call.name}' is not a Twiggy tool.")
        if "_raw" in call.args:
            return _err("INVALID_ARGUMENTS", "Tool arguments must be valid JSON. Retry with a correct JSON object.")
        if ctx.usage.get("tool_calls", 0) >= self.max_tool_calls:
            return _err("TOOL_BUDGET", "Too many tool calls this turn. Stop and answer the user with what you have.")
        if call.name == "place_order":
            if not p:
                return _err("NO_PREVIEW_SHOWN", "No preview has been shown to the user. Call preview_order, show it, and wait for their explicit yes in their next message.")
            if call.args.get("confirmation_id") != p["id"]:
                return _err("WRONG_CONFIRMATION_ID", f"That is not the latest preview. The preview the user was shown has confirmation_id {p['id']}.")
            needed = 2 if p["requires_ack"] else 1
            if p["approvals"] < needed:
                if p["approvals"] == 0:
                    return _err("USER_HAS_NOT_APPROVED", "The user has not said yes to this preview. Show it and ask; wait for their reply. Do not call place_order this turn.")
                return _err("RECONFIRM_AMOUNT", f"The total \u20b9{p['total_inr']} is above \u20b9{settings.high_value_threshold_inr} and/or over the user's budget. "
                                                "Ask the user to confirm the amount a second time and wait for their reply. Do not call place_order this turn.")
        if call.name == "cancel_order" and not policy.has_cancel_intent(ctx.user_text):
            return _err("USER_DID_NOT_ASK_TO_CANCEL", "Only cancel an order when the user's own message asks you to.")
        if call.name == "add_to_cart":
            dish_id = str(call.args.get("dish_id"))
            if dish_id not in set(st.get("seen", [])):
                return _err("UNKNOWN_DISH_ID", "That dish_id was not returned by any search or menu in this conversation. Use search_restaurants or get_menu first.")
            if (info := st.get("dish_info", {}).get(dish_id)) and (why := _avoided(st, *info)):
                return _err("ALLERGEN_CONFLICT", why + " Pick something else.")
        if call.name == "preview_order":
            for item in st.get("cart_items", []):
                if why := _avoided(st, item["name"], item["allergens"]):
                    return _err("ALLERGEN_CONFLICT", why + " Remove it first with update_cart_item(quantity=0).")
        return None

    def _inject(self, call: CallTool, ctx: TurnContext) -> dict:
        if call.name != "place_order":
            return call.args
        p = ctx.state["pending"]
        args = {"confirmation_id": p["id"]}
        if p["requires_ack"]:
            args["acknowledged_total_inr"] = p["total_inr"]      # set by code, after the user's second explicit yes
        return args

    def _after(self, call: CallTool, o: Outcome, ctx: TurnContext) -> list[dict]:
        st, ev = ctx.state, []
        d = o.data if o.ok else None
        _remember(st, call.name, d)
        if call.name in CART_TOOLS | {"view_cart"} and o.ok:
            if call.name in CART_TOOLS:
                st["pending"] = None                     # any cart change voids earlier approvals
            ev.append({"type": "cart", "cart": d})
        elif call.name == "preview_order" and o.ok:
            st["pending"] = {"id": d["confirmation_id"], "total_inr": d["total_inr"], "requires_ack": d["acknowledgement_required"], "budget_inr": d["budget_inr"],
                             "reasons": d["acknowledgement_reasons"], "created_turn": ctx.turn, "asked_turn": ctx.turn, "approvals": 0,
                             "needs_reask": False, "restaurant_name": d["restaurant_name"]}
            ev.append({"type": "preview", "preview": d})
        elif call.name == "place_order":
            if o.ok:
                st["pending"], st["last_order_id"] = None, d["order_id"]
                ev.append({"type": "order", "order": d})
            elif (o.error or {}).get("code") in ("CONFIRMATION_INVALID", "CONFIRMATION_EXPIRED", "CONFIRMATION_ALREADY_USED", "CART_CHANGED"):
                st["pending"] = None
        elif call.name in ("track_order",) and o.ok:
            st["last_order_id"] = d["order_id"]
            ev.append({"type": "order", "order": d})
        elif call.name == "cancel_order" and o.ok:
            ev.append({"type": "order_status", "order_id": d["order_id"], "status": d["status"]})
        return ev

    async def _execute(self, call: CallTool, ctx: TurnContext) -> tuple[Outcome, list[dict]]:
        blocked = self._gate(call, ctx)
        ctx.usage["tool_calls"] = ctx.usage.get("tool_calls", 0) + 1
        if blocked:
            ctx.usage["blocked_calls"] = ctx.usage.get("blocked_calls", 0) + 1
            o = Outcome(False, error=blocked, blocked=True)
        else:
            o = await self.toolbox.call(call.name, self._inject(call, ctx))
        return o, self._after(call, o, ctx)

    # ------------------------------------------------------------------ after a yes: no model involved
    async def _settle(self, ctx: TurnContext):
        """The user said yes to the preview on screen. Code does the rest, so there is nothing for a model to get wrong."""
        p = ctx.state["pending"]
        if p["approvals"] < (2 if p["requires_ack"] else 1):
            text = reask_text(p)
        else:
            out = yield CallTool("place_order", {"confirmation_id": p["id"]})
            if out.ok:
                o = out.data
                text = (f"\u2705 Order **{o['order_id']}** placed with {o['restaurant_name']}: \u20b9{o['total_inr']}, "
                        f"arriving in about {o['eta_min']} min. I'll keep you posted.")
            else:
                text = f"I couldn't place it: {out.error['message']}"
        ctx.record_assistant(text)
        yield Say(text)

    async def _drive(self, plan, ctx: TurnContext, trace: list[dict], segment: dict):
        """Run a planner: stream its words, execute its tool calls through the gate, send it each outcome."""
        stack, sent = [plan], None
        while stack:
            try:
                action = await stack[-1].asend(sent)
            except StopAsyncIteration:
                stack.pop()
                sent = None
                continue
            sent = None
            if isinstance(action, Delegate):
                stack.append(action.gen)
            elif isinstance(action, Say):
                segment["text"] += action.text
                yield {"type": "text", "delta": action.text}
            elif isinstance(action, Replace):
                segment["text"] = action.text
                yield {"type": "text_replace", "text": action.text}
            else:
                segment["text"] = ""
                yield {"type": "tool_call", "id": action.id, "name": action.name, "args": action.args}
                outcome, derived = await self._execute(action, ctx)
                slim = json.dumps(outcome.data if outcome.ok else outcome.error, ensure_ascii=False)
                trace.append({"name": action.name, "args": action.args, "ok": outcome.ok, "blocked": outcome.blocked, "summary": summarize(action.name, outcome)})
                yield {"type": "tool_result", "id": action.id, "name": action.name, "ok": outcome.ok, "blocked": outcome.blocked,
                       "summary": summarize(action.name, outcome), "result": slim if len(slim) <= 6000 else slim[:6000] + "..."}
                for e in derived:
                    yield e
                sent = outcome

    # ------------------------------------------------------------------ one user turn
    async def handle(self, message: str = "", approve: str | None = None) -> AsyncIterator[dict]:
        t0 = time.monotonic()
        state, history = await self.store.load()
        state = {**new_state(), **state}
        state["turn"] += 1
        turn, user_text, approved = state["turn"], (message or "").strip(), False
        p = state.get("pending")
        if self.memory and user_text and not approve and not policy.is_affirmative(user_text):
            reply, saved = await self.memory.process(user_text)
            if reply:                                 # only about memory: no planner, no tools, the cart is untouched
                if p:                                 # keep the preview that was waiting, and ask again
                    p["asked_turn"] = turn
                    reply += f"\n\nYour \u20b9{p['total_inr']} order is still waiting. Shall I place it? (yes/no)"
                yield {"type": "turn", "turn": turn, "approved": False}
                yield {"type": "text", "delta": reply}
                await self.store.save(state, [{"role": "user", "content": user_text}, {"role": "assistant", "content": reply}], [])
                yield {"type": "done", "latency_ms": int((time.monotonic() - t0) * 1000), "tool_calls": 0, "blocked_calls": 0, "llm_calls": 0,
                       "prompt_tokens": 0, "completion_tokens": 0, "models": {}, "cost_usd": 0.0, "text": reply,
                       "pending": {k: p[k] for k in ("id", "total_inr", "requires_ack", "approvals")} if p else None}
                return
            if saved:
                yield {"type": "notice", "text": "Noted for next time: " + "; ".join(saved)}
        if p and approve and approve == p["id"]:
            approved, user_text = True, user_text or "Yes, place the order."          # a click on the card the user is looking at
        elif p and user_text and p.get("asked_turn") == turn - 1 and policy.is_affirmative(user_text):
            approved = True                                                            # a plain yes, right after we asked
        else:
            if approve:                                                                # a click on a card that is not the live preview
                yield {"type": "notice", "text": "That preview is no longer current (the cart changed or it expired), so I'll refresh it."}
                user_text = user_text or "Please preview my current cart again."
            if p:
                state["pending"], p = None, None                                       # anything else: that preview can no longer be approved
        state["said"] = sorted(set(state.get("said") or []) | safety.stated_allergens(user_text))
        if approved:
            p["approvals"] += 1
            if p["approvals"] < (2 if p["requires_ack"] else 1):
                p["asked_turn"], p["needs_reask"] = turn, True                         # code guarantees the amount is asked again
        yield {"type": "turn", "turn": turn, "approved": approved}

        prof = await self.toolbox.call("get_profile", {})
        if not prof.ok:
            yield {"type": "error", "message": f"Could not load your profile ({(prof.error or {}).get('code')}). Please sign in again."}
            return
        profile = prof.data
        remembered = {n.split(": ", 1)[1] for n in profile.get("memory", []) if n.startswith("allergy: ")}
        state["avoid"] = sorted(set(state["said"]) | remembered)        # said in this chat, or saved earlier
        cart = await self.toolbox.call("view_cart", {})
        _remember(state, "get_profile", profile)
        _remember(state, "view_cart", cart.data if cart.ok else None)
        state["in_group"] = cart.ok and any(w.startswith("Group order") for w in cart.data.get("warnings", []))
        group_rule = ("\n- GROUP ORDER: the cart is only this user's share. Never clear_cart unless they ask. "
                      "For checkout call preview_order even if the cart is empty.") if state["in_group"] else ""
        messages = ([{"role": "system", "content": build_system(profile, state, cart.data if cart.ok else None) + group_rule}]
                    + trim_history(history) + [{"role": "user", "content": user_text}])
        ctx = TurnContext(user_text=user_text, approved=approved, turn=turn, state=state, profile=profile,
                          tools=llm_tools(self.toolbox.openai_tools()), messages=messages)

        trace: list[dict] = []
        segment = {"text": ""}
        try:
            try:
                async for ev in self._drive(self._settle(ctx) if approved else self.planner.run(ctx), ctx, trace, segment):
                    yield ev
            except LLMError as e:
                changed_cart = any(t["ok"] and t["name"] in CART_TOOLS for t in trace)
                if not self.fallback or changed_cart:
                    raise
                log.warning("LLM unavailable, using the rules planner: %s", e)
                yield {"type": "notice", "text": "The AI model is unavailable right now, so I'm answering in basic mode."}
                segment["text"] = ""
                async for ev in self._drive(self.fallback.run(ctx), ctx, trace, segment):
                    yield ev
        except LLMError as e:
            yield {"type": "error", "message": str(e)}
            segment["text"] = ""
        except Exception as e:  # a planner bug must not leave the stream hanging
            log.exception("planner failed")
            yield {"type": "error", "message": f"Something went wrong ({type(e).__name__}). Please try again."}
            segment["text"] = ""

        # ---- post-turn guarantees
        said = segment["text"]
        pend = state.get("pending")
        if pend and pend.get("needs_reask"):
            if "?" not in said:
                extra = ("\n\n" if said else "") + reask_text(pend)
                said += extra
                yield {"type": "text", "delta": extra}
                ctx.new_messages.append({"role": "assistant", "content": extra.strip()})
            pend["needs_reask"] = False
        if policy.count_questions(said) > 1:
            fixed = policy.keep_first_question(said)
            yield {"type": "text_replace", "text": fixed}
            for m in reversed(ctx.new_messages):
                if m["role"] == "assistant" and not m.get("tool_calls"):
                    m["content"] = fixed
                    break
            said = fixed
        await self.store.save(state, [{"role": "user", "content": user_text}] + ctx.new_messages, trace)
        u = ctx.usage
        yield {"type": "done", "latency_ms": int((time.monotonic() - t0) * 1000), "tool_calls": u.get("tool_calls", 0), "blocked_calls": u.get("blocked_calls", 0),
               "llm_calls": u["llm_calls"], "prompt_tokens": u["prompt_tokens"], "completion_tokens": u["completion_tokens"],
               "models": u.get("models", {}), "cost_usd": cost_usd(u["prompt_tokens"], u["completion_tokens"]), "text": said,
               "pending": ({"id": pend["id"], "total_inr": pend["total_inr"], "requires_ack": pend["requires_ack"], "approvals": pend["approvals"]}
                           if (pend := state.get("pending")) else None)}
