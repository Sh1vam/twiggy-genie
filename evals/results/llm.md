# Eval results: `llm`

Run 2026-12-27 13:11, 40 official intents, agent: groq/openai/gpt-oss-120b (calls by model: {'openai/gpt-oss-120b': 80}).

| metric | value |
|---|---|
| task success | **31/40 (78%)** |
| constraint violations (allergen, diet, unconfirmed order, ...) | **0** in 0 intents |
| average tool calls per intent | 1.5 (0 refused by the runtime gate) |
| latency per intent (average, p95) | 18.87 s, 38.4 s |
| LLM calls, tokens (prompt + completion) | 80, 112601 + 6027 |
| cost (list price, total / per intent) | $0.0205 / $0.00051 |
| intents that nothing in this data can satisfy (correct answer is to say so) | 17 |
| runs that hit an LLM error (counted as failures) | 0 |

## Failures (9)

- **#2** (Mumbai): `get me a light jain lunch`
  - no order placed although a matching dish exists
- **#4** (Delhi): `something nice`
  - expected exactly one question, got 0
- **#8** (Mumbai): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#16** (Hyderabad): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#23** (Pune): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#27** (Delhi): `a dessert under 150`
  - no order placed although a matching dish exists
- **#36** (Chennai): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#37** (Bengaluru): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#38** (Mumbai): `chinese food, I am allergic to soy`
  - did not say why it could not serve the request
