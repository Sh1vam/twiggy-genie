# Eval results: `llm`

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

## Failures (10)

- **#4** (Delhi): `something nice`
  - expected exactly one question, got 0
- **#7** (Bengaluru): `a vegetarian dinner without dairy under 350`
  - no order placed although a matching dish exists
- **#8** (Mumbai): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#9** (Delhi): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#13** (Bengaluru): `a dessert under 150`
  - no order placed although a matching dish exists
- **#14** (Mumbai): `a vegetarian dinner without dairy under 350`
  - no order placed although a matching dish exists
- **#16** (Hyderabad): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#21** (Delhi): `a vegetarian dinner without dairy under 350`
  - no order placed although a matching dish exists
- **#22** (Hyderabad): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#23** (Pune): `jain food, gluten free`
  - no order placed although a matching dish exists
