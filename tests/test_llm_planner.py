"""The LLM path end to end over real HTTP: LLMClient streaming + LLMPlanner + runtime gates + real MCP tools."""
import pytest

from app.agent.llm import LLMClient
from app.agent.planners import LLMPlanner
from app.agent.stores import MemoryStore
from app.config import settings
from tests import fake_llm
from tests.helpers import LiveServer, eval_token
from tests.test_agent import orders, results, turn


@pytest.fixture(scope="module")
def srv():
    from app.main import app
    s = LiveServer(app).start()
    yield s
    s.stop()


@pytest.fixture(scope="module")
def llm():
    s = LiveServer(fake_llm.app).start()
    yield LLMClient(s.base + "/v1", "test-key", "fake-model")
    s.stop()


async def test_llm_planner_orders_with_two_turns_and_a_yes(srv, llm, monkeypatch):
    monkeypatch.setattr(settings, "llm_price_in", 0.5)
    monkeypatch.setattr(settings, "llm_price_out", 1.5)
    tok, st, planner = eval_token(srv.base, "veg"), MemoryStore(), LLMPlanner(llm)
    fake_llm.LOG.clear()
    ev = await turn(srv, tok, st, planner, "order a masala dosa")
    assert [r["name"] for r in results(ev)] == ["search_restaurants", "add_to_cart", "preview_order"] and all(r["ok"] for r in results(ev))
    done = ev[-1]
    # three model calls; the preview summary is written by code
    assert done["type"] == "done" and done["text"].endswith("Shall I place it? (yes/no)") and done["llm_calls"] == 3
    assert done["prompt_tokens"] == 3000 and done["cost_usd"] == pytest.approx(3000 / 1e6 * 0.5 + 60 / 1e6 * 1.5)
    assert any(e["type"] == "preview" for e in ev) and orders(srv, tok) == []
    ev = await turn(srv, tok, st, planner, "yes")
    assert results(ev, "place_order")[0]["ok"] and len(orders(srv, tok)) == 1 and ev[-1]["llm_calls"] == 0
    assert not any(t["function"]["name"] == "place_order" for body in fake_llm.LOG for t in body["tools"])
    # history replayed to the model stays well-formed (the fake endpoint validates it)
    await turn(srv, tok, st, planner, "another masala dosa")
    assert any(m["role"] == "tool" for m in fake_llm.LOG[-1]["messages"])


async def test_a_rate_limited_model_is_swapped_for_the_fallback(llm):
    client = LLMClient(llm.base_url, "test-key", "fake-model", fallback_model="fake-small")
    fake_llm.FAIL_NEXT.extend([429] * (settings.llm_max_retries + 1))
    evs = [e async for e in client.stream([{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}], [])]
    assert next(e for e in evs if e["type"] == "usage")["model"] == "fake-small" and not fake_llm.FAIL_NEXT


@pytest.mark.parametrize("status", [429, 503, 400])
async def test_llm_client_retries_transient_errors(llm, status):
    fake_llm.FAIL_NEXT.append(status)
    evs = [e async for e in llm.stream([{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}], [])]
    assert any(e["type"] == "tool_calls" for e in evs) and not fake_llm.FAIL_NEXT


async def test_llm_failure_is_reported_not_raised(srv, llm):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()
    bad = LLMPlanner(LLMClient("http://127.0.0.1:9/v1", "k", "m", timeout=2))
    ev = await turn(srv, tok, st, bad, "order a masala dosa")
    assert any(e["type"] == "error" for e in ev) and ev[-1]["type"] == "done"


async def test_a_rejected_tuning_parameter_is_dropped_not_fatal(llm):
    client = LLMClient(llm.base_url, "test-key", "openai/gpt-oss-120b", provider="groq")
    fake_llm.LOG.clear()
    fake_llm.FAIL_NEXT.append(400)
    fake_llm.FAIL_BODY.append("property 'include_reasoning' is unsupported")
    evs = [e async for e in client.stream([{"role": "system", "content": "x"}, {"role": "user", "content": "hi"}], [])]
    assert any(e["type"] == "tool_calls" for e in evs)
    assert fake_llm.LOG[0]["reasoning_effort"] == "low" and "include_reasoning" not in fake_llm.LOG[-1]


class ListsOptions:
    """A small model that searches with invented filters, then lists options instead of acting."""
    async def stream(self, messages, tools):
        if messages[-1]["role"] == "user":
            yield {"type": "tool_calls", "calls": [{"id": "s1", "name": "search_restaurants",
                                                    "args": {"cuisine": "Indian", "max_total_inr": 500, "query": "dosa"}}]}
        else:
            yield {"type": "text", "delta": "Here are a few options. Which one would you like?"}


async def test_listing_instead_of_acting_still_previews(srv):
    tok, st = eval_token(srv.base, "veg"), MemoryStore()
    ev = await turn(srv, tok, st, LLMPlanner(ListsOptions()), "a masala dosa")
    assert [r["name"] for r in results(ev)] == ["search_restaurants", "add_to_cart", "preview_order"] and all(r["ok"] for r in results(ev))
    assert orders(srv, tok) == []                      # still waits for the yes
    await turn(srv, tok, st, LLMPlanner(ListsOptions()), "yes")
    assert len(orders(srv, tok)) == 1
