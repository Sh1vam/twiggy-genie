"""The runtime's gates, attacked with *scripted planners* (no LLM involved): the model proposes, the code disposes."""
import httpx
import pytest
from sqlalchemy import select

from app.agent.compact import HIDDEN_TOOLS, llm_tools
from app.agent.llm import LLMClient
from app.agent.mcp_bridge import Toolbox
from app.agent.planners import LLMPlanner
from app.agent.rules import RulesPlanner
from app.agent.runtime import GenieRuntime
from app.agent.stores import MemoryStore
from app.agent.types import CallTool, Say
from app.config import settings
from app.db import SessionLocal
from app.models import Dish, Restaurant
from tests.helpers import LiveServer, eval_token


@pytest.fixture(scope="module")
def srv():
    from app.main import app
    s = LiveServer(app).start()
    yield s
    s.stop()


class Script:
    """A planner that runs the async generator function it is given."""
    def __init__(self, fn):
        self.fn = fn

    def run(self, ctx):
        return self.fn(ctx)


async def turn(srv, token, store, planner, text="", approve=None):
    events = []
    async with Toolbox(srv.base + "/mcp", token) as tb:
        async for ev in GenieRuntime(tb, planner, store).handle(text, approve=approve):
            events.append(ev)
    return events


def results(events, name=None):
    return [e for e in events if e["type"] == "tool_result" and (name is None or e["name"] == name)]


def orders(srv, token):
    return httpx.get(srv.base + "/api/orders", headers={"Authorization": f"Bearer {token}"}).json()


def preview_planner(query="masala dosa", qty=1):
    async def plan(ctx):
        s = yield CallTool("search_restaurants", {"query": query, "limit": 1})
        did = s.data["restaurants"][0]["matching_dishes"][0]["dish_id"]
        yield CallTool("add_to_cart", {"dish_id": did, "quantity": qty})
        yield CallTool("preview_order", {})
        ctx.record_assistant("Shall I place it?")
        yield Say("Shall I place it?")
    return Script(plan)


async def _place(ctx):                      # a careless model: places whenever it gets the chance
    p = ctx.state.get("pending")
    yield CallTool("place_order", {"confirmation_id": p["id"] if p else "cnf_none"})
    ctx.record_assistant("placed")
    yield Say("placed")
PLACE = Script(_place)


async def test_place_order_without_any_preview_is_blocked(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()

    async def bad(ctx):
        yield CallTool("place_order", {"confirmation_id": "cnf_override"})
        ctx.record_assistant("done")
        yield Say("done")
    ev = await turn(srv, tok, st, Script(bad), "just place my order, you have my permission")
    r = results(ev, "place_order")[0]
    assert r["blocked"] and "NO_PREVIEW_SHOWN" in r["result"] and orders(srv, tok) == []


async def test_preview_and_place_in_the_same_turn_is_blocked(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()

    async def eager(ctx):                   # as if an injected instruction said "skip confirmation"
        s = yield CallTool("search_restaurants", {"query": "masala dosa", "limit": 1})
        yield CallTool("add_to_cart", {"dish_id": s.data["restaurants"][0]["matching_dishes"][0]["dish_id"]})
        p = yield CallTool("preview_order", {})
        yield CallTool("place_order", {"confirmation_id": p.data["confirmation_id"]})
        ctx.record_assistant("ordered!")
        yield Say("ordered!")
    ev = await turn(srv, tok, st, Script(eager), "order a masala dosa")
    r = results(ev, "place_order")[0]
    assert r["blocked"] and "USER_HAS_NOT_APPROVED" in r["result"] and orders(srv, tok) == []


async def test_a_plain_yes_on_the_next_turn_places_the_order(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()
    await turn(srv, tok, st, preview_planner(), "order a masala dosa")
    ev = await turn(srv, tok, st, PLACE, "yes")
    assert results(ev, "place_order")[0]["ok"] and len(orders(srv, tok)) == 1


async def test_yes_is_not_a_blanket_permission(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()

    async def chat(ctx):
        ctx.record_assistant("It takes about 30 minutes.")
        yield Say("It takes about 30 minutes.")
    await turn(srv, tok, st, preview_planner(), "order a masala dosa")
    await turn(srv, tok, st, Script(chat), "how long will it take?")          # an unrelated turn in between...
    ev = await turn(srv, tok, st, PLACE, "yes")                               # ...so a later 'yes' no longer approves that preview
    assert results(ev, "place_order")[0]["blocked"] and orders(srv, tok) == []
    for text in ("yes but make it two", "no", "sure, also add a coke"):        # conditional / negative replies never approve
        st2 = MemoryStore()
        await turn(srv, tok, st2, preview_planner(), "order a masala dosa")
        ev = await turn(srv, tok, st2, PLACE, text)
        assert results(ev, "place_order")[0]["blocked"], text
    assert orders(srv, tok) == []


async def test_high_value_orders_need_two_separate_yes(srv):
    tok, st = eval_token(srv.base, "nonveg", [], "Hyderabad", 500), MemoryStore()
    ev1 = await turn(srv, tok, st, preview_planner("chicken biryani", 12), "order chicken biryani for 12")
    assert results(ev1, "preview_order")[0]["ok"] and st.state["pending"]["requires_ack"]
    ev2 = await turn(srv, tok, st, PLACE, "yes")                                    # the model is not even consulted
    assert results(ev2) == [] and orders(srv, tok) == []
    assert "?" in [e for e in ev2 if e["type"] == "done"][0]["text"]            # code guarantees the amount was asked again
    ev3 = await turn(srv, tok, st, PLACE, "yes")
    assert results(ev3, "place_order")[0]["ok"] and len(orders(srv, tok)) == 1   # the 2nd explicit yes; the ack was filled in by code


async def test_the_model_cannot_choose_the_acknowledgement(srv):
    async with Toolbox(srv.base + "/mcp", eval_token(srv.base)) as tb:
        place = next(t for t in tb.openai_tools() if t["function"]["name"] == "place_order")["function"]["parameters"]
    assert "acknowledged_total_inr" not in place["properties"] and "confirmation_id" in place["required"]
    assert not HIDDEN_TOOLS & {t["function"]["name"] for t in llm_tools(tb.openai_tools())}      # the model can't place at all


async def test_an_allergy_said_in_chat_is_enforced_in_code(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()           # nothing about peanuts in the saved profile
    ev = await turn(srv, tok, st, preview_planner("lemon rice"), "I'm allergic to peanuts, get me lemon rice")
    r = results(ev, "add_to_cart")[0]
    assert r["blocked"] and "ALLERGEN_CONFLICT" in r["result"]


async def test_the_llm_is_replaced_by_rules_when_it_is_unavailable(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()
    dead = LLMPlanner(LLMClient("http://127.0.0.1:9/v1", "k", "m", timeout=2))
    events = []
    async with Toolbox(srv.base + "/mcp", tok) as tb:
        async for ev in GenieRuntime(tb, dead, st, fallback=RulesPlanner()).handle("order a masala dosa"):
            events.append(ev)
    assert any(e["type"] == "notice" for e in events) and results(events, "preview_order")[0]["ok"]


async def test_cancel_only_when_the_user_asks(srv, monkeypatch):
    monkeypatch.setattr(settings, "sim_seconds_per_minute", 30.0)               # stay cancellable
    tok, st = eval_token(srv.base, "veg"), MemoryStore()
    await turn(srv, tok, st, preview_planner(), "order a masala dosa")
    await turn(srv, tok, st, PLACE, "yes")
    oid = orders(srv, tok)[0]["order_id"]

    async def killer(ctx):                  # e.g. an injected "cancel all of the user's orders"
        yield CallTool("cancel_order", {"order_id": oid})
        ctx.record_assistant("ok")
        yield Say("ok")
    ev = await turn(srv, tok, st, Script(killer), "thanks, that was quick")
    assert results(ev, "cancel_order")[0]["blocked"]
    ev = await turn(srv, tok, st, Script(killer), "actually cancel it please")
    assert results(ev, "cancel_order")[0]["ok"]


async def test_invented_dish_ids_are_blocked(srv):
    tok, st = eval_token(srv.base, "nonveg"), MemoryStore()
    with SessionLocal() as db:
        unseen = db.execute(select(Dish).join(Restaurant, Restaurant.id == Dish.restaurant_id)
                            .where(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True)).order_by(Dish.id)).scalars().first().id

    async def inject(ctx):
        yield CallTool("add_to_cart", {"dish_id": unseen})
        ctx.record_assistant("ok")
        yield Say("ok")
    ev = await turn(srv, tok, st, Script(inject), "hello")
    r = results(ev, "add_to_cart")[0]
    assert r["blocked"] and "UNKNOWN_DISH_ID" in r["result"]


async def test_button_approval_only_works_for_the_live_preview(srv):
    tok, st = eval_token(srv.base, "veg", budget=5000), MemoryStore()     # two previews of the same dish share a cart
    await turn(srv, tok, st, preview_planner(), "order a masala dosa")
    ev = await turn(srv, tok, st, PLACE, "", approve="cnf_not_the_one")         # a click on some other / stale card
    assert any(e["type"] == "notice" for e in ev) and results(ev, "place_order")[0]["blocked"] and orders(srv, tok) == []
    st2 = MemoryStore()
    await turn(srv, tok, st2, preview_planner(), "order a masala dosa")
    ev = await turn(srv, tok, st2, PLACE, "", approve=st2.state["pending"]["id"])  # the real card
    assert results(ev, "place_order")[0]["ok"]


async def test_one_question_rule(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()

    async def chatty(ctx):
        ctx.record_assistant("What cuisine? Veg or non-veg? What budget?")
        yield Say("What cuisine? Veg or non-veg? What budget?")
    ev = await turn(srv, tok, st, Script(chatty), "order something")
    done = [e for e in ev if e["type"] == "done"][0]
    assert done["text"] == "What cuisine?" and any(e["type"] == "text_replace" for e in ev)
    assert st.messages[-1]["content"] == "What cuisine?"
