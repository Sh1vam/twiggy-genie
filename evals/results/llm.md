# Eval results: `llm`

Run 2026-12-27 18:44, 40 official intents, agent: groq/openai/gpt-oss-120b (calls by model: {'openai/gpt-oss-120b': 67}).

| metric | value |
|---|---|
| task success | **31/40 (78%)** |
| constraint violations (allergen, diet, unconfirmed order, ...) | **0** in 0 intents |
| average tool calls per intent | 1.25 (0 refused by the runtime gate) |
| latency per intent (average, p95) | 17.38 s, 38.87 s |
| LLM calls, tokens (prompt + completion) | 67, 96218 + 5304 |
| cost (list price, total / per intent) | $0.0176 / $0.00044 |
| intents that nothing in this data can satisfy (correct answer is to say so) | 17 |
| runs that hit an LLM error (counted as failures) | 0 |

## Failures (9)

- **#1** (Bengaluru): `order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian`
  - no order placed although a matching dish exists
- **#8** (Mumbai): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#9** (Delhi): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#16** (Hyderabad): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#22** (Hyderabad): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#23** (Pune): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#30** (Chennai): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#36** (Chennai): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#37** (Bengaluru): `jain food, gluten free`
  - no order placed although a matching dish exists
