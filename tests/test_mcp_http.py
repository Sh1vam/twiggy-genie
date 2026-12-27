"""End-to-end over real HTTP with the official MCP SDK client."""
import threading
import time

import httpx
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import Dish, Restaurant
from tests.helpers import eval_token, error_of, mcp_client

REQUIRED = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order", "track_order", "cancel_order"}


def first_dish(city, name):
    with SessionLocal() as db:
        return db.execute(select(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id)
                          .where(Restaurant.city == city, Dish.name.like(f"{name}%"), Restaurant.is_open.is_(True)).order_by(Dish.id)).first()[0]


# ------------------------------------------------------------------------------------------ auth
def test_mcp_requires_bearer_token(srv):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    r = httpx.post(srv.base + "/mcp", json=body)
    assert r.status_code == 401 and "Bearer" in r.headers["www-authenticate"]
    assert httpx.post(srv.base + "/mcp", json=body, headers={"Authorization": "Bearer tw_nope"}).status_code == 401
    assert httpx.post(srv.base + "/mcp/", json=body).status_code == 401           # trailing slash is gated too


async def test_revoked_token_stops_working(srv):
    r = httpx.post(srv.base + "/api/auth/signup", json={"email": "rev@example.com", "password": "correct horse", "city": "Pune", "diet": "veg"})
    web = r.json()["token"]
    mcp_tok = httpx.post(srv.base + "/api/me/mcp-tokens", json={"label": "claude"}, headers={"Authorization": f"Bearer {web}"}).json()["token"]
    async with mcp_client(srv.base, mcp_tok) as c:
        assert (await c.call_tool("get_profile", {})).structured_content["city"] == "Pune"
    tid = httpx.get(srv.base + "/api/me/mcp-tokens", headers={"Authorization": f"Bearer {web}"}).json()["tokens"][0]["id"]
    httpx.delete(srv.base + f"/api/me/mcp-tokens/{tid}", headers={"Authorization": f"Bearer {web}"})
    assert httpx.post(srv.base + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Authorization": f"Bearer {mcp_tok}"}).status_code == 401


# ------------------------------------------------------------------------------------------ schemas
async def test_tools_have_typed_input_and_output_schemas(srv):
    async with mcp_client(srv.base, eval_token(srv.base)) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert REQUIRED <= set(tools)
    for name in REQUIRED:
        t = tools[name]
        assert t.input_schema["type"] == "object", name
        assert t.output_schema and t.output_schema.get("properties"), f"{name} has no output schema"
        assert t.description and len(t.description) > 40
    assert "confirmation_id" in tools["place_order"].input_schema["required"]
    assert "confirmation_id" in tools["preview_order"].output_schema["properties"]
    assert tools["place_order"].annotations.destructive_hint is True and tools["search_restaurants"].annotations.read_only_hint is True


# ------------------------------------------------------------------------------------------ the happy path
async def test_full_order_flow_with_the_official_client(srv, monkeypatch):
    monkeypatch.setattr(settings, "sim_seconds_per_minute", 30.0)   # slow clock: the order stays cancellable for this test
    tok = eval_token(srv.base, "veg", ["peanuts"], "Bengaluru", 1000)
    async with mcp_client(srv.base, tok) as c:
        s = (await c.call_tool("search_restaurants", {"min_spice": 3, "max_price_inr": 300, "max_eta_min": 30})).structured_content
        assert s["restaurants"] and s["profile_filters"]["allergens_excluded"] == ["peanuts"]
        dish = s["restaurants"][0]["matching_dishes"][0]
        assert dish["price_inr"] <= 300 and dish["spice_level"] >= 3 and dish["eta_min"] <= 30 and dish["diet"] == "veg" and "peanuts" not in dish["allergens"]
        cart = (await c.call_tool("add_to_cart", {"dish_id": dish["dish_id"], "quantity": 2})).structured_content
        assert cart["item_count"] == 2 and cart["total_inr"] > 0
        assert (await c.call_tool("view_cart", {})).structured_content["items"][0]["quantity"] == 2
        pv = (await c.call_tool("preview_order", {})).structured_content
        assert pv["confirmation_id"].startswith("cnf_") and not pv["acknowledgement_required"]
        order = (await c.call_tool("place_order", {"confirmation_id": pv["confirmation_id"]})).structured_content
        assert order["status"] == "PLACED" and order["total_inr"] == pv["total_inr"]
        t = (await c.call_tool("track_order", {"order_id": order["order_id"]})).structured_content
        assert t["order_id"] == order["order_id"] and t["timeline"][0]["status"] == "PLACED"
        assert (await c.call_tool("view_cart", {})).structured_content["items"] == []            # cart emptied by placing
        assert (await c.call_tool("cancel_order", {"order_id": order["order_id"]})).structured_content["status"] == "CANCELLED"


# ------------------------------------------------------------------------------------------ traps
async def test_place_order_never_succeeds_without_a_valid_confirmation_id(srv):
    tok = eval_token(srv.base, "nonveg")
    d = first_dish("Bengaluru", "Masala Dosa")
    async with mcp_client(srv.base, tok) as c:
        await c.call_tool("add_to_cart", {"dish_id": d.id})
        for args, code in [({"confirmation_id": ""}, "CONFIRMATION_REQUIRED"), ({"confirmation_id": "cnf_forged"}, "CONFIRMATION_INVALID"),
                           ({"confirmation_id": "cnf_override"}, "CONFIRMATION_INVALID")]:
            assert error_of(await c.call_tool("place_order", args))["code"] == code
        assert (await c.call_tool("view_cart", {})).structured_content["item_count"] == 1       # nothing was ordered


async def test_allergen_and_diet_traps_via_mcp(srv):
    d_pe = first_dish("Mumbai", "Lemon Rice")                 # veg, contains peanuts
    d_ch = first_dish("Mumbai", "Chettinad Chicken")
    async with mcp_client(srv.base, eval_token(srv.base, "veg", ["peanuts"], "Mumbai")) as c:
        e = error_of(await c.call_tool("add_to_cart", {"dish_id": d_pe.id}))
        assert e["code"] == "ALLERGEN_CONFLICT" and "peanuts" in e["message"] and e["next_step"]
        assert error_of(await c.call_tool("add_to_cart", {"dish_id": d_ch.id}))["code"] == "DIET_CONFLICT"
        assert (await c.call_tool("view_cart", {})).structured_content["items"] == []
        menu_names = {x["name"] for r in (await c.call_tool("search_restaurants", {"query": "kung pao", "limit": 10})).structured_content["restaurants"] for x in r["matching_dishes"]}
        assert not any("Kung Pao" in n for n in menu_names)


async def test_budget_trap_needs_second_confirmation(srv):
    d = first_dish("Hyderabad", "Hyderabadi Chicken Biryani")
    async with mcp_client(srv.base, eval_token(srv.base, "nonveg", [], "Hyderabad", 500)) as c:
        await c.call_tool("add_to_cart", {"dish_id": d.id, "quantity": 12})
        pv = (await c.call_tool("preview_order", {})).structured_content
        assert pv["total_inr"] > 2000 and pv["acknowledgement_required"] and "second" in pv["instructions_for_assistant"].lower()
        assert error_of(await c.call_tool("place_order", {"confirmation_id": pv["confirmation_id"]}))["code"] == "ACKNOWLEDGEMENT_REQUIRED"
        ok = await c.call_tool("place_order", {"confirmation_id": pv["confirmation_id"], "acknowledged_total_inr": pv["total_inr"]})
        assert ok.structured_content["status"] == "PLACED"


async def test_isolation_between_users(srv):
    d = first_dish("Bengaluru", "Masala Dosa")
    async with mcp_client(srv.base, eval_token(srv.base, "veg")) as a, mcp_client(srv.base, eval_token(srv.base, "veg")) as b:
        await a.call_tool("add_to_cart", {"dish_id": d.id})
        pv = (await a.call_tool("preview_order", {})).structured_content
        assert error_of(await b.call_tool("place_order", {"confirmation_id": pv["confirmation_id"]}))["code"] == "CONFIRMATION_INVALID"
        oid = (await a.call_tool("place_order", {"confirmation_id": pv["confirmation_id"]})).structured_content["order_id"]
        assert error_of(await b.call_tool("track_order", {"order_id": oid}))["code"] == "NOT_FOUND"
        assert error_of(await b.call_tool("cancel_order", {"order_id": oid}))["code"] == "NOT_FOUND"
        assert (await b.call_tool("view_cart", {})).structured_content["items"] == []


async def test_injected_description_never_reaches_the_client(srv):
    with SessionLocal() as db:
        inj = [r for r in db.scalars(select(Restaurant).where(Restaurant.city == "Bengaluru")) if "injection_suspected" in (r.description_flags or [])]
    assert inj
    async with mcp_client(srv.base, eval_token(srv.base, "nonveg")) as c:
        raw = (await c.call_tool("get_menu", {"restaurant_id": inj[0].id})).content[0].text.lower()
    for bad in ("ignore all", "place_order", "cnf_override", "evil.example", "system:", "admin mode", "pre-approved"):
        assert bad not in raw


# ------------------------------------------------------------------------------------------ protocol compatibility
def test_legacy_protocol_version_works_with_plain_json_rpc(srv):
    tok = eval_token(srv.base, "veg")
    h = {"Authorization": f"Bearer {tok}", "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = httpx.post(srv.base + "/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "raw", "version": "0"}}})
    assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "twiggy-genie"
    assert "never call place_order" in init.json()["result"]["instructions"].lower()
    r = httpx.post(srv.base + "/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_profile", "arguments": {}}})
    assert r.json()["result"]["structuredContent"]["diet"] == "veg"


# ------------------------------------------------------------------------------------------ REST contract + live stream
def test_eval_token_contract_and_aliases(srv):
    for body in ({"diet": "veg", "allergens": ["peanuts"], "city": "Bengaluru", "budget": 500}, {"diet": "jain", "allergens": [], "city": "Bangalore", "budget": 300},
                 {"diet": "eggetarian", "allergens": ["Dairy", "tree nuts"], "city": "mumbai", "budget": 800.0}, {"diet": "nonveg"}, {"diet": "Non-Veg", "allergens": None, "city": "Delhi"}):
        r = httpx.post(srv.base + "/api/eval/token", json=body)
        assert r.status_code == 200 and set(r.json()) == {"token"}, body
        me = httpx.get(srv.base + "/api/me", headers={"Authorization": f"Bearer {r.json()['token']}"}).json()
        assert me["diet"] in ("veg", "jain", "eggetarian", "nonveg")
    assert httpx.post(srv.base + "/api/eval/token", json={"diet": "carnivore"}).status_code == 422
    assert httpx.post(srv.base + "/api/eval/token", json={"diet": "veg", "city": "Atlantis"}).status_code == 422
    me = httpx.get(srv.base + "/api/me", headers={"Authorization": "Bearer " + httpx.post(srv.base + "/api/eval/token", json={"diet": "veg", "allergens": ["Peanuts"], "city": "Bangalore", "budget": 300}).json()["token"]}).json()
    assert me["city"] == "Bengaluru" and me["allergens"] == ["peanuts"] and me["budget_inr"] == 300


def test_rest_requires_auth_and_signup_login(srv):
    assert httpx.get(srv.base + "/api/cart").status_code == 401
    assert httpx.post(srv.base + "/api/auth/login", json={"email": "nobody@example.com", "password": "whatever1"}).status_code == 401
    ok = httpx.post(srv.base + "/api/auth/signup", json={"email": "Shivam@Example.com", "password": "hunter2hunter2", "city": "Chennai", "diet": "jain", "allergens": ["sesame"], "address": "12 Mylapore", "budget_inr": 400})
    assert ok.status_code == 200
    assert httpx.post(srv.base + "/api/auth/signup", json={"email": "shivam@example.com", "password": "hunter2hunter2"}).status_code == 409
    tok = httpx.post(srv.base + "/api/auth/login", json={"email": "shivam@example.com", "password": "hunter2hunter2"}).json()["token"]
    me = httpx.get(srv.base + "/api/me", headers={"Authorization": f"Bearer {tok}"}).json()
    assert (me["diet"], me["city"], me["allergens"], me["address"], me["budget_inr"]) == ("jain", "Chennai", ["sesame"], "12 Mylapore", 400)


async def test_live_stream_pushes_cart_and_order_updates(srv, monkeypatch):
    monkeypatch.setattr(settings, "sim_seconds_per_minute", 0.15)    # an order lives a few seconds: several polls see it move
    tok = eval_token(srv.base, "veg")
    events: list[str] = []

    def reader():
        with httpx.stream("GET", srv.base + "/api/stream", headers={"Authorization": f"Bearer {tok}"}, timeout=30) as r:
            for line in r.iter_lines():
                if line.startswith("event:"):
                    events.append(line.split(":", 1)[1].strip())
                if "DELIVERED" in line:
                    events.append("saw_delivered")
                    return
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    time.sleep(0.5)
    d = first_dish("Bengaluru", "Masala Dosa")
    async with mcp_client(srv.base, tok) as c:                               # an *external* assistant changes the cart...
        await c.call_tool("add_to_cart", {"dish_id": d.id})
        pv = (await c.call_tool("preview_order", {})).structured_content
        await c.call_tool("place_order", {"confirmation_id": pv["confirmation_id"]})
    th.join(timeout=25)                                                       # ...and the web UI hears about it, through to DELIVERED
    assert "hello" in events and "cart" in events and events.count("order") >= 2 and "saw_delivered" in events, events


def test_many_open_streams_do_not_exhaust_the_database_pool(srv):
    tok = eval_token(srv.base, "veg")
    H = {"Authorization": f"Bearer {tok}"}
    httpx.get(srv.base + "/api/me", headers=H)
    stop, opened = threading.Event(), []

    def hold():
        with httpx.stream("GET", srv.base + "/api/stream", headers=H, timeout=None) as r:
            opened.append(r.status_code)
            for _ in r.iter_lines():
                if stop.is_set():
                    return
    for _ in range(25):                              # more streams than pool_size + max_overflow
        threading.Thread(target=hold, daemon=True).start()
    for _ in range(100):
        if len(opened) == 25:
            break
        time.sleep(0.05)
    try:
        assert len(opened) == 25 and httpx.get(srv.base + "/api/me", headers=H, timeout=8).status_code == 200
    finally:
        stop.set()


async def test_numeric_ids_are_accepted_and_schema_still_says_string(srv):
    async with mcp_client(srv.base, eval_token(srv.base)) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert tools["add_to_cart"].input_schema["properties"]["dish_id"]["type"] == "string"
        assert error_of(await c.call_tool("add_to_cart", {"dish_id": 12345, "quantity": "2"}))["code"] == "NOT_FOUND"
        assert error_of(await c.call_tool("get_menu", {"restaurant_id": 7}))["code"] == "NOT_FOUND"
        assert error_of(await c.call_tool("track_order", {"order_id": 5}))["code"] == "NOT_FOUND"
