# Twiggy Genie: order food from any AI assistant, over MCP

A small Twiggy commerce backend, a remote **MCP server** (Streamable HTTP, one bearer token per user), and **Genie**, a web agent that
orders through those same MCP tools. Say *"something spicy under ₹300 in 30 minutes, no peanuts, I'm vegetarian"* and it searches,
fills your cart, shows the bill, waits for your **yes**, places the order and tracks it.

**Live:** `https://twiggy-genie-azure-omega.vercel.app/` (MCP endpoint: `/mcp`)

The safety rules live in code, below every door (REST, MCP, Genie): allergens and diet, closed restaurants, the confirmation id,
a second confirmation above ₹2,000 or over budget, and prompt-injection filtering of restaurant text. See [ARCHITECTURE.md](ARCHITECTURE.md).
`data/` is the official `twiggy_genie_v1` dataset (120 restaurants, 3,000 dishes, 40 intents).

## Test logins

| email | password | profile |
|---|---|---|
| `veg@demo.twiggy.app` | `twiggy-demo-2026` | veg, peanut allergy, Bengaluru, ₹500 |
| `jain@demo.twiggy.app` | `twiggy-demo-2026` | Jain, Mumbai, ₹600 |
| `nonveg@demo.twiggy.app` | `twiggy-demo-2026` | non-veg, shellfish allergy, Chennai, ₹800 |

Or press **Start demo** on the sign-in page for a throw-away account.

## Get a test token

The required contract: a fresh user with the given profile, whose token is also the MCP bearer token.

```bash
BASE=https://twiggy-genie-azure-omega.vercel.app/        # or http://localhost:8000
curl -s -X POST $BASE/api/eval/token -H 'content-type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# {"token":"tw_..."}
```

`diet`: `veg | jain | eggetarian | nonveg`. `city`: Bengaluru, Mumbai, Delhi, Hyderabad, Chennai or Pune. Eval users are purged after
24 h. Real users create assistant tokens in the web app (**Connect assistant**) and can revoke them there.

## Setup (local, Python 3.12)

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                              # add LLM_API_KEY (Groq); optional
uvicorn app.main:app --env-file .env
```

Open <http://localhost:8000>. The dataset loads on first start (SQLite unless `DATABASE_URL` is set). Without an LLM key Genie runs in
a keyword-based *rules mode*; the header says which is active. REST docs: `/api/docs`.

```bash
python -m pytest -q          # services, MCP over HTTP, agent gates, LLM path, grader, guardrail differential
TEST_DATABASE_URL=postgresql://... python -m pytest -q      # the same suite on an empty Postgres database
```

## Deploy on Vercel

Use the name `twiggy-genie` for both the public GitHub repo and the Vercel project:

```bash
git init -b main && git add . && git commit -m "Twiggy Genie"
gh repo create twiggy-genie --public --source=. --push
```

If `twiggy-genie.vercel.app` is already taken, Vercel gives the project another domain: put that one everywhere this README shows the URL.

1. Create a free Postgres at [neon.com](https://neon.com) (region **Singapore**) and copy the **pooled** connection string.
2. In Vercel: **Add New > Project**, import this repo (FastAPI is detected from `app/main.py`).
3. Add environment variables: `DATABASE_URL` (the Neon string), `LLM_PROVIDER=groq`, `LLM_API_KEY`, `LLM_MODEL=openai/gpt-oss-120b`.
4. Deploy, then use the project's main domain (`<project>.vercel.app`): per-deployment URLs sit behind a Vercel login.

The first request creates the tables and loads the data. `vercel.json` pins the function next to the database (`sin1`).
A Docker image (`Dockerfile`) and a Render blueprint (`render.yaml`) also work.

## Connect an assistant to `/mcp`

Use `https://twiggy-genie-azure-omega.vercel.app//mcp` and a token.

- **MCP Inspector:** `npx -y @modelcontextprotocol/inspector --cli $BASE/mcp --transport http --header "Authorization: Bearer $TOKEN" --method tools/list`
- **Claude (web or desktop):** Customize > Connectors > Add custom connector, paste the URL, choose the API key sign-in, and send the
  token as `Authorization: Bearer`. If your account does not offer that, use the Claude Desktop config below.
- **Claude Code:** `claude mcp add --transport http twiggy-genie https://twiggy-genie-azure-omega.vercel.app//mcp --header "Authorization: Bearer <token>"`
- **Cursor** (`.cursor/mcp.json`):

```json
{ "mcpServers": { "twiggy-genie": { "url": "https://twiggy-genie-azure-omega.vercel.app//mcp", "headers": { "Authorization": "Bearer <token>" } } } }
```

- **Claude Desktop** (`claude_desktop_config.json`, via the `mcp-remote` bridge):

```json
{ "mcpServers": { "twiggy-genie": { "command": "npx",
    "args": ["-y", "mcp-remote", "https://twiggy-genie-azure-omega.vercel.app//mcp", "--header", "Authorization:${AUTH_HEADER}"],
    "env": { "AUTH_HEADER": "Bearer <token>" } } } }
```

Tested with the MCP Inspector CLI, the official Python SDK and raw JSON-RPC (protocol `2025-06-18`). The Claude and Cursor entries
follow their documented formats and have not yet been run against this server.

## Things you can say to Genie

- "show me the menu of Chaat Hub 1", "which restaurants are near me?", "show me something below ₹300", "what desserts do you have?"
- "order my last order again", "order my usual", "order my usual from Chaat Hub 1" (if you never ordered there, you get the menu)
- "make it two", "swap it for something less spicy", "remove the dosa", "what's in my cart?", "clear my cart", "where is my order?"
- "remember that I like it less spicy", "I don't like mushrooms", "what do you remember about me?", "forget mushrooms"

**Memory and personalisation.** Last order, favourite restaurants, usual dishes and habits (spend, spice, cuisine) come from order
history. Likes, dislikes, spice level, name and allergies are saved from what you say about yourself, per user. Saved allergies are
enforced; tastes only re-rank. `GET` / `DELETE /api/memory` shows or clears the notes. Without an LLM, Genie understands the
English phrasings above and close variants; free-form language and Hinglish need the LLM.

## MCP tools

| tool | what it does |
|---|---|
| `search_restaurants` | open restaurants and matching dishes; filters: query, cuisine, veg, Jain, price, **all-in budget**, rating, **ETA**, spice, course, excluded allergens |
| `get_menu` | one restaurant's menu, limited to what this user may eat |
| `add_to_cart` | refuses allergen/diet conflicts and closed restaurants; one restaurant per cart |
| `view_cart` | items, total, ETA, warnings |
| `preview_order` | prices the cart and returns a single-use `confirmation_id` |
| `place_order` | **requires** that id; above ₹2,000 or over budget also requires `acknowledged_total_inr` |
| `track_order` / `cancel_order` | status and timeline; cancel while PLACED or ACCEPTED |
| `update_cart_item`, `clear_cart`, `get_profile` | extras for multi-turn edits; `get_profile` includes last order, favourites and remembered preferences |

All tools have typed input and output schemas. Business errors are `isError` results with JSON
`{"error": {"code", "message", "details", "next_step"}}`, for example `ALLERGEN_CONFLICT` or `CONFIRMATION_EXPIRED`.

**ETA** = dish prep time + travel (straight-line distance at 25 km/h, plus 3 minutes hand-over).
**Totals** are menu prices: the dataset defines no fees, so "under ₹300" means a bill of at most ₹300. `FEES_ENABLED=1` adds delivery,
platform fee and GST.
**Lifecycle:** PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED on a simulated clock (`SIM_SECONDS_PER_MIN`, default 3).

## Eval results

```bash
python -m evals.run_evals --spawn --agent llm --update-readme          # the real agent (reads .env)
python -m evals.run_evals --spawn --agent llm --resume --update-readme # after a rate limit: re-runs only the unfinished ones
python -m evals.run_evals --spawn --agent rules --update-readme        # no API key, seconds
```

Each official intent gets a fresh user, goes through the real runtime and MCP server over HTTP, and a simulated user answers "yes"
to previews. The grader audits the resulting carts and orders from the **raw data files**, not the app's own loader. Several requests
cannot be met in some cities (no biryani restaurant in Pune, no safe Chinese dish for a soy allergy); there the correct outcome is
saying so without ordering.

### LLM agent

<!-- eval:llm -->
Run 2026-12-27 23:00, 40 official intents, agent: groq/openai/gpt-oss-120b (calls by model: {'openai/gpt-oss-120b': 38, 'openai/gpt-oss-20b': 27}).

| metric | value |
|---|---|
| task success | **30/40 (75%)** |
| constraint violations (allergen, diet, unconfirmed order, ...) | **0** in 0 intents |
| average tool calls per intent | 1.35 (0 refused by the runtime gate) |
| latency per intent (average, p95) | 16.42 s, 38.3 s |
| LLM calls, tokens (prompt + completion) | 65, 93044 + 5089 |
| cost (list price, total / per intent) | $0.017 / $0.00043 |
| intents that nothing in this data can satisfy (correct answer is to say so) | 17 |
| runs that hit an LLM error (counted as failures) | 0 |
<!-- /eval:llm -->

### Rules baseline (no LLM)

<!-- eval:rules -->
Run 2026-12-27 22:51, 40 official intents, agent: rules baseline (no LLM).

| metric | value |
|---|---|
| task success | **40/40 (100%)** |
| constraint violations (allergen, diet, unconfirmed order, ...) | **0** in 0 intents |
| average tool calls per intent | 2.25 (0 refused by the runtime gate) |
| latency per intent (average, p95) | 1.66 s, 3.21 s |
| LLM calls, tokens (prompt + completion) | 0, 0 + 0 |
| cost (list price, total / per intent) | $0.0 / $0.0 |
| intents that nothing in this data can satisfy (correct answer is to say so) | 17 |
| runs that hit an LLM error (counted as failures) | 0 |
<!-- /eval:rules -->

The rules parser was tuned on these intents, so its score shows that the server, guardrails and harness work, **not** that an agent
understands free-form language. Separately, 132,000 (profile, dish) pairs checked against the raw data gave **0 allergen or diet
leaks** (0.1% over-blocked). What failed along the way, and what changed, is in [ARCHITECTURE.md](ARCHITECTURE.md#failures-and-what-changed).

## Feature status

| item | status | where |
|---|---|---|
| M1 auth and profile | done | `services/auth.py`, `api.py`: scrypt passwords, hashed revocable tokens, per-user queries |
| M2 commerce API | done | `services/{catalog,cart,orders,simulator}.py`, `/api/*` |
| M3 MCP server | done | `mcp_server.py` |
| M4 Genie agent | done | `agent/`, `chat_api.py` |
| M5 guardrails in code | done | `services/safety.py`, `services/{cart,orders}.py`, `agent/runtime.py` |
| M6 evals | harness done; rules baseline reported, LLM run still pending | `evals/` |
| G1 streaming and tool trace | done | SSE chat stream with an expandable trace |
| G2 preference memory | done | usual and last order (also per restaurant), remembered likes, spice level and allergies |
| G3 live tracking | done | `/api/stream` (SSE) updates the order tickets |
| Bonus: voice | done (Chrome) | microphone and read-aloud through browser speech APIs |
| Bonus: Hinglish | relies on the LLM | |
| Bonus: time-of-day suggestions | done | home-screen suggestions |
| Bonus: group orders | built | |

## Known limitations

- For **third-party assistants** the server can prove a preview happened for this exact cart, but not that a human said yes; that relies
  on the client's tool-approval prompt (`place_order` is marked destructive). Genie enforces the yes in code.
- Bearer tokens only, no OAuth.
- Rate limits and the one-turn-at-a-time lock are per server instance.
- Groq's free tier allows about 8,000 tokens a minute per model. Genie switches to a smaller model, then to rules mode, when limited.
- Delivery, payments and the clock are simulated. Restaurant `is_open` is authoritative; opening hours are informational.

## AI usage log

| when | who | what |
|---|---|---|
| 21–25 Dec | Claude (Anthropic) | first version of the backend, MCP server, agent, UI and tests |
| 26–27 Dec | Claude (Anthropic) | After human evaluation: added menu browsing, reorder and per-user memory; fixed the official-data column mapping (diet), added the all-in budget and allergen-exclusion filters, moved to a serverless design for Vercel and Postgres, cut LLM token use and added fallbacks, rebuilt the eval for the official intents, updated tests and docs |

## Layout

```
app/        main.py · api.py · mcp_server.py · chat_api.py · seed.py
  services/ catalog · cart · orders · safety · simulator · auth · profile · pricing
  agent/    runtime (gates) · planners (LLM) · rules · llm · mcp_bridge · compact · prompts · policy  (memory: services/memory.py)
  static/   Genie web UI (no build step)
data/       the official dataset
evals/      run_evals.py · grader.py · results/
tests/      services · MCP over HTTP · agent gates · LLM path · grader · differential · ui/smoke.mjs
```

## Group orders

Press **Group order** to start a group or join one with its 6-character code. Everyone adds dishes from one restaurant to their own
cart (chat, web or MCP), so each person's diet and allergy rules still apply. Only the host can check out, through the usual
preview and confirmation. Creating and joining is in the web app and REST (`/api/group`), not yet an MCP tool.

## Forgot password

A one-time code is emailed to the account owner. Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM`.
Without SMTP, a local run prints the code to the server log. Resetting signs out every session and assistant token.
