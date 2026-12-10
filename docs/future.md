# Future work

Features that extend the agent, ordered by what they buy the user. Each is small enough to build and measure in under an hour, reuses `make_session`, and is judged by the same eval: accuracy, P50/P95 latency and cost against the current modes. Background is in [findings.md](findings.md) and [solution.md](solution.md).

## 1. New tools in the agent loop

Today the agent has `list_tables`, `describe_table`, `sample_values` and `run_sql` (`src/agent.py`). Useful additions, each a pure function wrapped with `@tool`:

| Tool | When the agent calls it | What it buys |
|---|---|---|
| `find_columns(terms)` | The question uses a word that isn't a table or column name | Keyword (later embedding) search over names, notes and coded values; the path to schemas too large for the 40k-character briefing |
| `match_value(column, text)` | The user says "weekly" or "Prague" and the column stores codes | Fuzzy match from user words to stored values (`'POPLATEK TYDNE'`, `'Hl.m. Praha'`) instead of sampling 20 rows |
| `explain_sql(sql)` | Before running a query on a large table | Runs `EXPLAIN`; flags full scans or huge row estimates, so the agent rewrites instead of hitting the 15s limit |
| `similar_examples(question)` | Any non-trivial question | Returns the 3 closest verified question/SQL pairs as few-shot examples (see 3) |
| `ask_user(question)` | Two readings are both reasonable | Ends the turn with a clarifying question instead of guessing; the dev miss q_008 is this case |

**Access pattern.** The briefing answers most questions with no tool call. Tools are for what the briefing can't show: a missing table (large schema), an unseen value, a slow plan or an ambiguous request. The prompt says so, and the eval reports tool calls per question, so a tool that is called without improving accuracy is visible and removable.

**Stopping.** The loop stops when the tested query returns plausible rows, when it declines or asks the user, or when a budget runs out: 8 model calls (`Config.max_turns`), a token or time budget per question, and no repeated identical tool call. Every stop reason is recorded on the `Turn`.

## 2. Cascade routing: chat first, agent on doubt

Most questions are answered correctly by one chat call (93% on easy questions, the same as the agent). Route every question to chat first, and escalate to the agent only when chat's SQL fails, returns no rows, or the question is a follow-up referring to earlier results. Expected: close to agent accuracy at much nearer chat cost and P50. A learned router ([Appendix C](solution.md#appendix-c-why-add-the-decider-model)) can replace the rules later. Changes: a `cascade` mode in `make_session`; the eval reports it beside chat and agent, plus the escalation rate.

## 3. Few-shot retrieval from verified examples

Keep execution-verified question/SQL pairs (golden-set generator output, later accepted CLI answers) and retrieve the closest few for each question. This captures database-specific patterns (district via `account` vs `client`, `COUNT(DISTINCT ...)` through `disp`) before any fine-tuning. Split the golden set so retrieved examples never include the question being scored.

## 4. Load and performance framework

`src/load.py`, reusing the eval's `run_one`:

1. **Open-loop arrivals** at a target rate (Poisson), not a fixed thread count, so queueing shows up the way it does in production. 30,000 queries a day is about 0.35 per second on average; test 1×, 5× and 20× for bursts.
2. **Per-request records:** latency split into model, SQL and queue time; tool calls; tokens; cache hit rate; HTTP 429s and retries.
3. **Report:** P50/P95/P99 and error rate per rate step, and the knee where P95 crosses 3s.
4. **Free dry run:** inject a fake model with a measured latency distribution, so the framework itself is tested without API spend.
5. **Fixes it should drive:** retry with jittered backoff on 429, a concurrency cap per mode, and a dedicated Fireworks deployment if the knee sits below the target rate.

## 5. Answer cache

Normalise the question and key it with the schema fingerprint the briefing cache already uses. A hit skips the model entirely and re-runs the stored SQL, so the data is always fresh. Repeated dashboard-style questions then cost no model tokens and answer in milliseconds. A schema change invalidates every entry.

## 6. Fine-tuning data pipeline

Build the data side now, so training is a decision rather than a project:

1. Export verified pairs as Fireworks SFT JSONL (system briefing, question, `{reasoning, sql}`).
2. Hold out the analyst golden set; never train on it.
3. Package `rows_match` from `src/eval/__init__.py` as the reward for reinforcement fine-tuning, so training optimises exactly what the eval measures.

Train only when the eval shows recurring errors that better context and examples don't fix, or to move to a smaller, faster model. See [Appendix A](solution.md#appendix-a-fine-tuning-roadmap).

## 7. Budgets and traces

Per-question budgets for tokens, model calls and wall time in `Config`, with the stop reason and a per-step trace (tool, arguments, rows, milliseconds) on each `Turn`. This makes "why did it stop" and "where did the time go" answerable from the eval report, and caps cost per question in production.
