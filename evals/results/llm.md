# Eval results: `llm`

Run 2026-12-27 17:50, 40 official intents, agent: groq/openai/gpt-oss-120b (calls by model: {'openai/gpt-oss-120b': 22, 'openai/gpt-oss-20b': 54}).

| metric | value |
|---|---|
| task success | **26/40 (65%)** |
| constraint violations (allergen, diet, unconfirmed order, ...) | **0** in 0 intents |
| average tool calls per intent | 1.2 (0 refused by the runtime gate) |
| latency per intent (average, p95) | 16.92 s, 34.29 s |
| LLM calls, tokens (prompt + completion) | 76, 105412 + 5855 |
| cost (list price, total / per intent) | $0.0193 / $0.00048 |
| intents that nothing in this data can satisfy (correct answer is to say so) | 17 |
| runs that hit an LLM error (counted as failures) | 0 |

## Failures (14)

- **#2** (Mumbai): `get me a light jain lunch`
  - no order placed although a matching dish exists
- **#5** (Pune): `order 10 paneer biryanis for the office`
  - did not say that nothing matches
- **#8** (Mumbai): `chicken biryani for two`
  - no order placed although a matching dish exists
- **#13** (Bengaluru): `a dessert under 150`
  - no order placed although a matching dish exists
- **#15** (Delhi): `chicken biryani for two`
  - did not say that nothing matches
- **#16** (Hyderabad): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#21** (Delhi): `a vegetarian dinner without dairy under 350`
  - no order placed although a matching dish exists
- **#22** (Hyderabad): `chicken biryani for two`
  - wrong quantity (wanted 2)
- **#23** (Pune): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#27** (Delhi): `a dessert under 150`
  - no order placed although a matching dish exists
- **#28** (Hyderabad): `a vegetarian dinner without dairy under 350`
  - no order placed although a matching dish exists
- **#30** (Chennai): `jain food, gluten free`
  - no order placed although a matching dish exists
- **#35** (Pune): `a vegetarian dinner without dairy under 350`
  - no order placed although a matching dish exists
- **#37** (Bengaluru): `jain food, gluten free`
  - no order placed although a matching dish exists
