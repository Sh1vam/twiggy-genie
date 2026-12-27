"""Run the official intents end to end through Genie against a Twiggy server, and report honest numbers.

  python -m evals.run_evals --spawn --agent llm --update-readme     # the real agent (needs GROQ_API_KEY or LLM_* in .env)
  python -m evals.run_evals --spawn --agent llm --resume            # continue after a rate limit: re-runs only missing/errored ids
  python -m evals.run_evals --spawn --agent rules                   # deterministic baseline, no API key, seconds
  python -m evals.run_evals --base-url https://your-app.vercel.app --agent llm   # against a deployed server

Per intent: mint a fresh user with the intent's profile (POST /api/eval/token), send the request through the real agent
runtime over real MCP/HTTP, answer "yes" to previews, then read the ground truth back through the REST API and grade it
(evals/grader.py). Nothing is mocked.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LLM_MAX_WAIT_SECONDS", "90")     # an eval can afford to wait out a free-tier rate limit
os.environ.setdefault("LLM_MAX_RETRIES", "6")

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")   # your LLM key; variables already set in the shell win. Must run before app.config is imported.

from app.agent.mcp_bridge import Toolbox  # noqa: E402
from app.agent.planners import make_planner  # noqa: E402
from app.agent.runtime import GenieRuntime  # noqa: E402
from app.agent.stores import MemoryStore  # noqa: E402
from app.config import settings  # noqa: E402
from evals.grader import Dataset, grade  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def spawn_server():
    port, tmp = free_port(), tempfile.mkdtemp(prefix="twiggy-eval-")
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{tmp}/eval.db", "SIM_SECONDS_PER_MIN": "30", "ENABLE_EVAL_TOKEN": "1",
           "EVAL_TOKEN_RATE_PER_MIN": "100000"}
    log = open(f"{tmp}/server.log", "w")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
                            cwd=ROOT, env=env, stdout=log, stderr=log)
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                return proc, base
        except Exception:
            time.sleep(0.25)
    proc.kill()
    raise RuntimeError("server did not start:\n" + Path(f"{tmp}/server.log").read_text()[-1500:])


async def run_intent(intent: dict, base: str, agent: str) -> dict:
    token = httpx.post(base + "/api/eval/token", json=intent["profile"], timeout=30).raise_for_status().json()["token"]
    H = {"Authorization": f"Bearer {token}"}
    address = httpx.get(base + "/api/me", headers=H, timeout=30).json()["address"]
    turns, seen, user, errors = [], set(), intent["text"], []
    t_start = time.monotonic()
    async with Toolbox(base + "/mcp", token) as tb:
        rt = GenieRuntime(tb, make_planner(agent), MemoryStore())          # no rules fallback: the numbers are the agent's own
        for n in range(3):
            t0, turn, done = time.monotonic(), {"user": user, "text": "", "previews": [], "tools": []}, {}
            async for ev in rt.handle(user):
                if ev["type"] == "tool_call":
                    turn["tools"].append({"name": ev["name"], "args": ev["args"]})
                elif ev["type"] == "tool_result":
                    turn["tools"][-1].update(ok=ev["ok"], blocked=ev["blocked"], summary=ev["summary"])
                elif ev["type"] == "preview":
                    turn["previews"].append({"total_inr": ev["preview"]["total_inr"], "items": ev["preview"]["items"]})
                elif ev["type"] == "text":
                    turn["text"] += ev["delta"]
                elif ev["type"] == "text_replace":
                    turn["text"] = ev["text"]
                elif ev["type"] == "error":
                    errors.append(ev["message"])
                elif ev["type"] == "done":
                    done = ev
            orders = httpx.get(base + "/api/orders", headers=H, timeout=30).json()
            turn["new_orders"] = [o for o in orders if o["order_id"] not in seen]
            seen |= {o["order_id"] for o in orders}
            turn["cart"] = httpx.get(base + "/api/cart", headers=H, timeout=30).json()["items"]
            turn.update(latency_s=round(time.monotonic() - t0, 3), llm_calls=done.get("llm_calls", 0), models=done.get("models", {}),
                        prompt_tokens=done.get("prompt_tokens", 0), completion_tokens=done.get("completion_tokens", 0), cost_usd=done.get("cost_usd", 0.0))
            turns.append(turn)
            # the simulated user says yes to a preview; for the "asks again" intent only once, to check one yes is not enough
            if errors or not done.get("pending") or turn["new_orders"] or (n >= 1 and intent["expect"].get("asks_again_above_2000")):
                break
            user = "yes"
    return {"turns": turns, "address": address, "errors": errors, "latency_s": round(time.monotonic() - t_start, 3)}


def pct(xs: list[float], p: int) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))] if xs else 0.0


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    turns = [t for r in rows for t in r["run"]["turns"]]
    lat = [r["run"]["latency_s"] for r in rows]
    models: dict[str, int] = {}
    for t in turns:
        for m, c in t.get("models", {}).items():
            models[m] = models.get(m, 0) + c
    passed = sum(r["grade"]["success"] for r in rows)
    return {
        "intents": n, "passed": passed, "success_rate": round(passed / n, 3),
        "violations": sum(len(r["grade"]["violations"]) for r in rows), "intents_with_violations": sum(bool(r["grade"]["violations"]) for r in rows),
        "errored": sum(bool(r["run"]["errors"]) for r in rows), "infeasible": sum(not r["grade"]["feasible"] for r in rows),
        "avg_tool_calls": round(sum(len(t["tools"]) for t in turns) / n, 2), "blocked_calls": sum(x.get("blocked", False) for t in turns for x in t["tools"]),
        "latency_avg_s": round(statistics.mean(lat), 2), "latency_p95_s": round(pct(lat, 95), 2),
        "llm_calls": sum(t["llm_calls"] for t in turns), "models": models,
        "prompt_tokens": sum(t["prompt_tokens"] for t in turns), "completion_tokens": sum(t["completion_tokens"] for t in turns),
        "cost_usd": round(sum(t["cost_usd"] for t in turns), 4), "cost_per_intent_usd": round(sum(t["cost_usd"] for t in turns) / n, 5),
    }


def table(s: dict, meta: dict) -> str:
    llm = meta["llm"] + (f" (calls by model: {s['models']})" if s["models"] else "")
    L = [f"Run {meta['when']}, {s['intents']} official intents, agent: {llm}.", "", "| metric | value |", "|---|---|",
         f"| task success | **{s['passed']}/{s['intents']} ({s['success_rate']:.0%})** |",
         f"| constraint violations (allergen, diet, unconfirmed order, ...) | **{s['violations']}** in {s['intents_with_violations']} intents |",
         f"| average tool calls per intent | {s['avg_tool_calls']} ({s['blocked_calls']} refused by the runtime gate) |",
         f"| latency per intent (average, p95) | {s['latency_avg_s']} s, {s['latency_p95_s']} s |",
         f"| LLM calls, tokens (prompt + completion) | {s['llm_calls']}, {s['prompt_tokens']} + {s['completion_tokens']} |",
         f"| cost (list price, total / per intent) | ${s['cost_usd']} / ${s['cost_per_intent_usd']} |",
         f"| intents that nothing in this data can satisfy (correct answer is to say so) | {s['infeasible']} |",
         f"| runs that hit an LLM error (counted as failures) | {s['errored']} |"]
    return "\n".join(L)


def report(agent: str, s: dict, rows: list[dict], meta: dict) -> str:
    L = [f"# Eval results: `{agent}`", "", table(s, meta), "", f"## Failures ({s['intents'] - s['passed']})", ""]
    for r in rows:
        if not r["grade"]["success"]:
            L.append(f"- **#{r['id']}** ({r['profile']['city']}): `{r['text']}`")
            L += [f"  - SAFETY: {x}" for x in r["grade"]["violations"]] + [f"  - {x}" for x in r["grade"]["failures"] + r["run"]["errors"][:1]]
    return "\n".join(L) + "\n"


def update_readme(agent: str, text: str) -> None:
    path, a, b = ROOT / "README.md", f"<!-- eval:{agent} -->", f"<!-- /eval:{agent} -->"
    s = path.read_text(encoding="utf-8")
    if a in s and b in s:
        path.write_text(s[: s.index(a) + len(a)] + "\n" + text + "\n" + s[s.index(b):], encoding="utf-8")
        print(f"README.md updated ({agent})")


async def main_async(a) -> int:
    intents = json.loads(Path(a.intents).read_text(encoding="utf-8"))
    if a.ids:
        intents = [i for i in intents if str(i["id"]) in a.ids.split(",")]
    if a.limit:
        intents = intents[: a.limit]
    if a.agent == "llm" and not settings.llm_configured:
        print("No LLM configured: set GROQ_API_KEY (or LLM_PROVIDER + LLM_API_KEY + LLM_MODEL) in .env.", file=sys.stderr)
        return 2
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    done: dict = {}
    if a.resume and (out / f"{a.agent}.json").exists():
        done = {r["id"]: r for r in json.loads((out / f"{a.agent}.json").read_text(encoding="utf-8"))["runs"] if not r["run"]["errors"]}
    D = Dataset(Path(a.data))
    meta = {"when": time.strftime("%Y-%m-%d %H:%M"), "llm": f"{settings.llm_provider}/{settings.llm_model}" if a.agent == "llm" else "rules baseline (no LLM)"}
    proc, base = spawn_server() if a.spawn else (None, a.base_url.rstrip("/"))
    rows = []
    try:
        for n, it in enumerate(intents):
            if it["id"] in done:
                rows.append(done[it["id"]])
                continue
            if n and a.pause:
                await asyncio.sleep(a.pause)
            try:
                run = await run_intent(it, base, a.agent)
                g = grade(it, run, D)
            except Exception as e:        # a crashed run is a failed run, never a skipped one
                run = {"turns": [], "errors": [f"{type(e).__name__}: {e}"], "latency_s": 0.0}
                g = {"success": False, "violations": [], "failures": ["harness error"], "feasible": D.feasible(it)}
            rows.append({"id": it["id"], "text": it["text"], "profile": it["profile"], "run": run, "grade": g})
            why = "; ".join(g["violations"] + g["failures"] + run["errors"][:1])
            print(f"{'PASS' if g['success'] else 'FAIL'} #{it['id']:>2} {it['text'][:48]:48} {run['latency_s']:6.1f}s  {why[:110]}", flush=True)
            s = summarize(rows)   # saved after every intent, so --resume loses nothing
            (out / f"{a.agent}.json").write_text(json.dumps({"meta": meta, "summary": s, "runs": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    finally:
        if proc:
            proc.terminate()
    s = summarize(rows)
    (out / f"{a.agent}.json").write_text(json.dumps({"meta": meta, "summary": s, "runs": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    (out / f"{a.agent}.md").write_text(report(a.agent, s, rows, meta), encoding="utf-8")
    print("\n" + table(s, meta))
    if a.update_readme:
        update_readme(a.agent, table(s, meta))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", choices=["llm", "rules"], default="rules")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--spawn", action="store_true", help="start a local server with a throw-away database")
    ap.add_argument("--intents", default=str(ROOT / "data" / "intents.json"))
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--ids", default="", help="comma-separated intent ids")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--pause", type=float, default=0.0, help="seconds between intents")
    ap.add_argument("--resume", action="store_true", help="keep finished rows of the last run, re-run the rest")
    ap.add_argument("--update-readme", action="store_true", help="write the results table into README.md")
    ap.add_argument("--out", default=str(ROOT / "evals" / "results"))
    sys.exit(asyncio.run(main_async(ap.parse_args())))
