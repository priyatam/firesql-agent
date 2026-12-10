# Decider

## Objective

Add a `routed` mode. Score each question with the Fireworks System One model `accounts/fireworks/models/rune`. The score picks the existing chat or agent path, or `web` for questions that are not about the database. Rune never writes SQL.

Do not run strands-decider locally. Do not upload a Strands Decider checkpoint. Fireworks does not host `StrandsAgents/strands-decider-31B-gemma4-v2-2611`. `accounts/fireworks/models/gemma-4-31b-it` is an on-demand chat model and is not a substitute.

## API

`POST https://api.fireworks.ai/inference/v1/systemone` with `Authorization: Bearer FIREWORKS_API_KEY`.

The body is one frozen model:

- `model`: `accounts/fireworks/models/rune`
- `state`: the question
- `questions`: one entry, key `difficulty`, `type` `choice`, `instructions` `How hard is this question to answer with SQL on the database, or does it need the web?`
- `criteria` on that question:

| key | text |
| --- | --- |
| easy | one table, a filter, or a count |
| medium | a join, a grouping, or a follow-up |
| hard | several joins, ambiguity, or an earlier result |
| web | not about the database: live or outside facts such as prices, news, or weather |

Chat completions against rune return 400. Do not reuse `chat()` in `src/fireworks.py`. Output tokens are 0.

Read `answers.difficulty.choice` and `answers.difficulty.confidence`. Map `usage.input_tokens`, `usage.cached_input_tokens`, and `usage.output_tokens` (always 0) onto `Usage`.

## Code

Put this in `src/decider.py`. Pure functions. Frozen Pydantic models for the request, the response, and `Route`. No bare dicts in the core. Plain names. No name starts with an underscore. Constants at the top of the module.

- `request_body(question)` returns the request model.
- `route_for(difficulty)` returns the mode and model for that score.
- `parse_response(payload)` returns a `Route`.
- `decide(question, api_key)` posts the body and returns a `Route`. It is the only network call.

`Route` fields: `difficulty`, `mode` (`chat`, `agent` or `web`), `model`, `confidence`, `usage`.

## Paths

| difficulty | mode | model |
| --- | --- | --- |
| easy | chat | `accounts/fireworks/models/glm-5p3-flash` |
| medium | agent | `accounts/fireworks/models/glm-5p3-flash` |
| hard | agent | `accounts/fireworks/models/kimi-k3` |
| web | web | `accounts/fireworks/models/glm-5p3-flash`, via `web.answer` (no SQL) |

On `FireworksError`, use chat on `accounts/fireworks/models/glm-5p3-flash`.

## Wiring

`decide` returns a `Route`. Copy `mode` and `model` onto `Config` with `model_copy`, then call `make_session` once per question. `make_session` already branches: agent calls `build_agent` with `cfg.model`; chat calls `answer` with `cfg.model`. Pass `chat` or `agent` on that `Config`. A session built at startup ignores a later `Route`. Rune does not call the agent.

`src/cli.py` and `src/eval/__init__.py` build one session before the questions. In `routed` mode, call `decide`, copy the route, then `make_session`, inside the per-question loop. Add `routed` beside `chat` and `agent` in `MODES`.

A `web` route opens no session: no SQL and no agent. The CLI calls `web.answer`, which runs a DuckDuckGo search (`ddgs` with its default `auto` backend: DuckDuckGo plus fallback engines, because DuckDuckGo alone answers automated searches with a bot check; top 5 results) and then one `fireworks.chat` call on the base model, `glm-5p3-flash`, that answers from those results and cites them. Web answers stay out of the SQL conversation history. The eval scores a web route as wrong, because every eval question is about the database.

## Cost

Published serverless price for Rune 26B-A4B: $0.042 per 1M input tokens, $0.0084 cached, $0 output. Assume about 120 uncached input tokens per question. 30,000 decisions are about $0.15. That is the router only, not the SQL model.

## Tests

Never call Fireworks. Inject the HTTP response. Run `uv run pytest`.
