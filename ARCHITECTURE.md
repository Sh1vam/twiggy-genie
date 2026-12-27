# Architecture

## One rule that shapes everything

A language model, or text that has steered one, can ask for anything. So nothing that protects the user's health or money
is decided by the model. Each protection is a check in ordinary code, placed **below every entry point**.

```mermaid
flowchart LR
  EXT[Claude / Cursor / any MCP client] -->|Bearer token| MCP
  UI[Genie web UI] -->|SSE chat| RT[GenieRuntime: gates]
  RT <--> PL[Planner: LLM, rules as fallback]
  RT -->|MCP, dispatched in-process| MCP[/mcp: 11 typed tools/]
  UI -->|REST + live SSE| API[/api/]
  subgraph F[one FastAPI app: a Vercel function]
    MCP --> S[Service layer: catalog, cart, orders, groups, safety, reset]
    API --> S
    RT
  end
  S --> DB[(Supabase Postgres / SQLite)]
  S -->|reset code| MAIL[SMTP server]
```

**One service layer under thin adapters.** If REST and MCP each implemented "can this dish be added?", they would drift, and the
weaker door would become the way in. MCP and REST handlers only translate; `services/` decides.

**Genie is an MCP client of its own server.** Every bug or missing field an external assistant would hit, Genie hits first. A
serverless function cannot call itself on `127.0.0.1`, so the same JSON-RPC requests, with the same bearer auth, are handed to the
ASGI app in-process.

**Nothing lives between requests except the database.** Each `/mcp` request gets its own stateless transport; order status is
computed from timestamps when read; live updates poll the database and the browser reconnects every minute. So any instance can
serve any request, and a cart filled by Claude appears in the web app even if another instance handled it.

## Data model

```mermaid
erDiagram
  users ||--o{ api_tokens : "has (SHA-256 only)"
  users ||--o| carts : has
  carts ||--o{ cart_items : contains
  restaurants ||--o{ dishes : serves
  dishes ||--o{ cart_items : "is in"
  users ||--o{ order_previews : "confirmation ids"
  users ||--o{ orders : places
  users ||--o{ user_memories : "told us"
  orders ||--o{ order_events : timeline
  users ||--o{ conversations : has
  conversations ||--o{ chat_messages : holds
  users ||--o{ group_orders : hosts
  group_orders ||--o{ group_members : has
  users ||--o| group_members : "is in"
  users ||--o| password_resets : "pending code (hash)"
```

`orders` keeps a snapshot of items and prices, so later catalogue changes don't rewrite history. Every user-owned query filters by
`user_id`; someone else's order or confirmation id gets the same answer as a nonexistent one.
The one deliberate exception is a group order: members see each other's display names, dishes and subtotals, and the status of
the order the host placed. They do not see an address.

## Guardrails, layer by layer

| risk | first line | backstop |
|---|---|---|
| allergen or diet | search and menus never return unsafe dishes (names only, to explain) | `add_to_cart` refuses by id; preview and place re-check |
| allergy said in chat ("no peanuts") | `exclude_allergens` search filter | Genie blocks adding or previewing such a dish, though the profile lacks it |
| closed restaurant | excluded from search | add, preview and place all refuse |
| order without consent | tool description and server instructions | confirmation id (server); Genie's model is not given `place_order` at all |
| over ₹2,000 or over budget | preview flags it | `place_order` refuses without the exact total; Genie needs two yeses |
| injected restaurant text | cut at load time; raw text never leaves the database | fenced as data for the LLM; gates make obeying it useless |
| invented ids, stray cancels | prompt | Genie blocks dish ids it never saw, and cancels the user did not ask for |

Allergen matching expands group words ("nuts" covers peanuts and tree nuts) and also reads dish **names**, so a paneer dish whose
label forgot dairy is still blocked. It errs towards blocking.

## Why the confirmation id lives in code

A prompt saying "always confirm first" is a request. An id is a **capability** the code can check:

- only `preview_order` can mint it, so a preview of the real cart happened;
- it is random, so neither a model nor an injected description can guess it;
- it is bound to the user and to a hash of restaurant, items, quantities, prices and total: "make it two" after a preview voids it;
- it is single-use (a conditional `UPDATE`, so concurrent calls yield exactly one order), expires in 10 minutes, and a newer
  preview supersedes it.

It does **not** prove that a human said yes: a third-party assistant can preview and place in one go. Genie closes that gap in code:
it places only if the user's own message, right after the preview, is a plain yes ("yes but make it two" is not), or they pressed
the button on the latest preview card. No model call is involved in that step.

## Group orders

A 6-character code links users, and **each member keeps their own cart**. Nothing is merged until checkout, which gives:

- every add is checked against that member's own diet and allergies, whether it comes from the web app, Genie or MCP, with no
  new tools;
- preview and place re-check each member, including allergies saved from their chat, and build one bill delivered to the host;
- only the host can preview or place (members get `GROUP_MEMBER`), and the preview names whose dish each line is;
- the confirmation id covers the combined cart, so a member changing their dishes after the preview voids it;
- one restaurant (picked by the first dish), one city, at most 10 people, and a 6-hour life, so a forgotten group cannot block
  personal orders.

The budget check uses the members' budgets added together, not the host's alone, although the order is placed under the host's
account. The ₹2,000 second confirmation still applies. Other members' dishes and their cost are left out of the host's habits
and usual order. In a group, Genie's prompt says the cart is only the user's share and not to clear it; the rules planner
enforces that in code.

## Forgot password

A one-time 8-character code is emailed to the account over SMTP. Only its hash is stored. It lasts 15 minutes, allows 5 tries
(counted with a conditional `UPDATE`, so parallel guesses cannot exceed them) and can be requested once a minute. The request
gets the same answer whether or not the account exists. A successful reset revokes every token, assistant tokens included. The
public demo logins are excluded. Without SMTP, a local run logs the code and Vercel answers 503.

## How the agent decides to ask or act

The profile already answers diet, allergens, city and budget, so those are never asked.

- **Act** when there is something to search on: a dish, cuisine, craving or constraint. A preview is cheap, reversible and is itself
  a question ("shall I place it?"), so a good guess beats an interview.
- **Ask one question** when there is nothing to search on ("something nice"), when an edit has nothing to act on ("make it two" with
  an empty cart), or when a missing detail changes cost (headcount for "food for the team").
- **Always ask** before spending. This part is code, not judgement.

The LLM gets this policy in its prompt; the runtime trims a reply with several questions to the first one.

## Personalisation and memory

Two sources, both per user. **Behaviour** (last order, favourite restaurants, usual dishes, spend, spice and cuisine habits) is
computed from order history when read, so it is never stale. **Statements** ("I like it less spicy", "I'm allergic to soy") are
saved in `user_memories`.

Only code writes a note, and only from the user's own message; the model has no "remember" tool. Otherwise one injected restaurant
description could plant a lasting instruction that survives into every later chat. A note can make Genie stricter (a saved allergy
is enforced like a profile one) or change ranking, never loosen a rule. One-off requests ("no peanuts today") are not saved.

## Working within a small LLM budget

Groq's free tier allows about 8,000 tokens a minute. So the model sees short tool descriptions and compact results
(`agent/compact.py`), only the previous turn's tool calls, the current cart in the system prompt, and no tools the code runs itself.
The preview summary is written by code and ends the turn. On a rate limit Genie tries a smaller model, then the rules planner.

## Prompt injection

Descriptions are normalised (invisible characters, HTML comments), split into sentences and matched against instruction-like
patterns. **From the first match onwards, everything is dropped.** In the official data this flags 8 restaurants and keeps exactly
their first, harmless sentence (tested). Pattern filters can be evaded by new phrasing, so the gates above are what is relied on.

## Failures and what changed

1. **A vegetarian could order mutton.** The loader did not read the official `veg_type` column and guessed diet from dish names, so
   43 non-veg dishes (Rogan Josh) were labelled veg. The eval passed anyway, because the grader used the same loader. Fix: read the
   column; treat an unknown diet as non-veg; make the grader and a 132,000-pair test read the raw files.
2. **First run of the official intents: 28/40** on the previous version. The keyword planner searched for dishes literally called
   "gluten free" or "without dairy", and filtered "under ₹350" by dish price while fees pushed the bill past it.
3. **"There is no Chinese food" (36/40).** The soy exclusion dropped dishes before the profile check could say why, so Genie claimed
   nothing existed. Excluded dishes are now reported with the reason.

4. **"hi" ordered a paneer dish.** Search matched inside words ("hi" is in "chilli"), and the no-LLM planner treated any message as an
   order; "no" after a preview started another one. The eval never says "hi", so it passed. Fix: whole-word matching, handle small
   talk and questions first (they cannot touch the cart), and regression tests with ordinary chat.

## Trade-offs and next steps

- **Polling instead of push.** Works on serverless with only a database, at the cost of queries while a tab is open. Redis pub/sub
  would remove that.
- **Per-instance rate limits and turn lock.** A shared store would make them global.
- **Search filters the catalogue in Python.** Fine for 3,000 dishes; a real catalogue needs a search index.
- **Menu prices as totals.** The dataset has no fees; `FEES_ENABLED=1` shows the realistic bill.
- **Groups are created and joined in the web app or REST only.** There is no MCP tool for that yet.
- **The host cannot remove a member or their dishes.** If one member's cart blocks checkout, they must fix it, or the host ends
  the group.
- **One-off exclusions in chat** ("no peanuts today") apply while that member adds, not at the host's checkout.
- **Next:** OAuth for one-click connectors, MCP elicitation so third-party clients must ask the human, and paraphrased intents so
  the agent is tested on language it was not tuned against.
