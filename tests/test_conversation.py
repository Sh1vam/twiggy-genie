"""Everyday messages and long-term memory, through the real runtime and MCP (the no-LLM planner, so it is deterministic)."""
from app.agent.mcp_bridge import Toolbox
from app.agent.rules import RulesPlanner
from app.agent.runtime import GenieRuntime
from app.agent.stores import MemoryStore
from app.db import SessionLocal
from app.services import auth, catalog
from app.services.memory import DbMemory, extract
from tests.helpers import eval_token

CART = {"add_to_cart", "preview_order", "place_order"}


async def say(srv, token, store, message):
    with SessionLocal() as db:
        uid = auth.user_for_token(db, token).id
    tools, previews, text = [], [], ""
    async with Toolbox(srv.base + "/mcp", token) as tb:
        async for ev in GenieRuntime(tb, RulesPlanner(), store, memory=DbMemory(uid)).handle(message):
            if ev["type"] == "tool_call":
                tools.append(ev["name"])
            elif ev["type"] == "preview":
                previews.append(ev["preview"])
            elif ev["type"] == "done":
                text = ev["text"]
    return tools, previews, text


async def test_small_talk_and_questions_never_order_anything(srv):
    token, store = eval_token(srv.base, "veg", [], "Bengaluru", 2000), MemoryStore()
    for message in ["hi", "thanks", "no", "show menu", "show me something below 300", "what desserts do you have?",
                    "what's in my cart?", "what can you do?", "which restaurants are near me?"]:
        tools, _, text = await say(srv, token, store, message)
        assert text and not CART & set(tools), (message, tools, text)
    tools, _, text = await say(srv, token, store, "show me the menu of Chaat Hub 1")
    assert "get_menu" in tools and "Chaat Hub 1" in text and "₹" in text


async def test_reorder_the_last_and_usual_dish(srv):
    token, store = eval_token(srv.base, "veg", [], "Bengaluru", 2000), MemoryStore()
    await say(srv, token, store, "order a masala dosa")
    await say(srv, token, store, "no")
    _, previews, _ = await say(srv, token, store, "order a masala dosa")
    assert sum(i["quantity"] for i in previews[-1]["items"]) == 1          # the declined one did not pile up
    first_place = previews[-1]["restaurant_name"]
    await say(srv, token, store, "yes")
    for message in ["order my last ordered dish", f"order my usual from {first_place}"]:
        _, previews, text = await say(srv, token, store, message)
        assert previews and previews[-1]["restaurant_name"] == first_place and len(previews[-1]["items"]) == 1, text
        await say(srv, token, store, "no")
    tools, _, text = await say(srv, token, store, "order my usual from Chaat Hub 1")
    assert "add_to_cart" not in tools and "haven't ordered" in text


async def test_memory_is_learnt_from_the_user_and_enforced_later(srv):
    token = eval_token(srv.base, "veg", [], "Bengaluru", 2000)
    _, _, text = await say(srv, token, MemoryStore(), "I am allergic to peanuts")
    assert "remember" in text
    tools, previews, _ = await say(srv, token, MemoryStore(), "order lemon rice")        # a brand-new conversation
    assert not previews and "add_to_cart" not in tools
    _, _, text = await say(srv, token, MemoryStore(), "what do you remember about me?")
    assert "allergy: peanuts" in text
    await say(srv, token, MemoryStore(), "forget everything")
    _, previews, _ = await say(srv, token, MemoryStore(), "order lemon rice")
    assert previews


def test_only_statements_about_oneself_are_remembered():
    assert extract("I like it less spicy") == [("spice", "mild")] and extract("I don't like mushrooms") == [("dislike", "mushrooms")]
    for request in ["I'd like a masala dosa", "no peanuts please", "something nice", "call me a cab"]:
        assert extract(request) == []


def test_search_matches_words_not_fragments(db, make_user):
    user = make_user("veg", [], "Bengaluru")
    assert not catalog.search(db, user, query="hi").restaurants          # used to match "c(hi)lli paneer"
    assert catalog.search(db, user, query="noodle").restaurants
