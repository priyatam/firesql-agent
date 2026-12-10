# Reports

## Summary

Both grounded modes pass every target, and the naive one-line prompt fails because a model that never sees the schema invents it. The agent is the most accurate mode, and its lead is on the harder questions: 179 against 173 of 200 on the golden set, all of it on tier 2 and 3 (the two tie on tier 1), and every turn of every conversation on the follow-up set. Testing its query is what buys this: the agent without the previous result's rows also scored 46/46 on follow-ups. That accuracy costs about 2.4× as much as chat and 0.9s more at P50, still more than 12× under GPT-5.5. So chat stays the right choice for fast one-off lookups, and the agent for conversations and harder questions; a router that picks per question is the natural next step. The misses left are mostly ambiguous questions rather than invented schema: 16 golden questions defeat both modes, and on the dev question the agent missed, it counted owners by the client's district where the answer key uses the account's. The caveat is one run per mode: the 6-question gap is within what two runs of the same mode can differ by, and the golden set's answer key comes from a model.

## Success metrics

Each mode is judged on five dimensions, each with a target for a usable interactive product.

| Dimension | Metric | Target | Why |
|---|---|---|---|
| Accuracy | Execution accuracy on the 200-question golden set | ≥ 85%, and far above the naive prompt | Wrong SQL is the main failure of naive text-to-SQL |
| Follow-ups | Turns correct, and conversations with every turn correct (15 conversations, 46 turns) | ≥ 90% of turns, ≥ 80% of conversations | The CLI is conversational; one wrong turn derails the rest |
| Latency | End-to-end P50 and P95 per question | P50 < 3s, P95 < 5s | Interactive use |
| Cost | Cost per day at 30,000 queries | ≤ $15 a day, at least 7× under GPT-5.5 ($105–424) | Proprietary-model unit economics don't work at this volume |
| Reliability | Questions with no runnable SQL | ≤ 1% | The user should always get a query or a clear error |

We also track internal numbers with no target: model calls and tool calls per question, prompt-cache hit rate, tokens in and out, and CLI startup time.

## Scorecard (version 0.2, latest run)

| | Baseline (naive prompt) | Chat | Agent |
|---|---|---|---|
| **Accuracy, golden (200)** | 4% ❌ | 86% (173) ✅ | **90%** (179) ✅ |
| Tier 1 / 2 / 3 | 1% · 5% · 5% | 93% · 88% · 77% | 93% · 91% · 83% |
| Dev (10 given) | 0/10 | 10/10 | 9/10 |
| **Follow-up turns (46)** | n/a | 96% ✅ | **100%** ✅ |
| Conversations fully correct (15) | n/a | 87% ✅ | **100%** ✅ |
| **Latency P50 / P95** | 1.68s / 3.21s | **0.98s / 1.52s** ✅ | 1.85s / 2.77s ✅ |
| **Cost per day at 30k** | $3.18 | **$3.64** ✅ | $8.56 ✅ |
| **No runnable SQL** | 94% ❌ | **0%** ✅ | 0.5% ✅ |
| *Model calls / tool calls per question* | 1 / 0 | 1 / 0 | 2.1 / 2.1 |
| *Prompt-cache hit rate* | 0% | 97% | 96% |
| *Tokens in / out per question* | 44 / 199 | 2,384 / 80 | 6,312 / 134 |
| *Startup (schema cached)* | n/a | 0.39s | 1.29s |

Accuracy, latency and cost are from the golden set; follow-ups from the follow-up set. All runs are from 2026-11-25 on the final v0.2 code (any database through SQLAlchemy), and accuracy matches the earlier v0.2 run (86% and 90%). GPT-5.5 would cost $105–424 a day for the same prompts.


## Dev questions

The 10 dev questions, as recorded in `eval/dev_answers.json`. The answers come from chat mode, the default `uv run cli` mode, which scored 10/10. Agent mode scored 9/10: on q_008 it counted owners by the client's district, where the answer key uses the account's district.

| ID | Tier | Question | Answer (chat mode) | Chat | Agent |
|---|---|---|---|---|---|
| q_001 | 1 | How many bank accounts are located in the Prague region? | COUNT(DISTINCT a.account_id) = 554 | ✅ | ✅ |
| q_002 | 1 | What is the total approved loan amount for loans whose contract is finished and fully paid with no problems? | total_approved_amount = 18603216 | ✅ | ✅ |
| q_003 | 1 | How many disposition records represent account owners (not authorized users)? | COUNT(*) = 4500 | ✅ | ✅ |
| q_004 | 1 | What is the average monthly loan payment amount across all loans? | avg_monthly_payment = 4190.6642228739 | ✅ | ✅ |
| q_005 | 2 | How many female clients live in districts where the average salary is greater than 10,000? | COUNT(*) = 636 | ✅ | ✅ |
| q_006 | 2 | How many distinct clients are account owners for at least one account in the Prague region? | COUNT(DISTINCT d.client_id) = 554 | ✅ | ✅ |
| q_007 | 2 | What is the total transaction amount for account 1 during 1997? | total_amount = 96418 | ✅ | ✅ |
| q_008 | 3 | For each district in the south Moravia region, how many distinct account owners are there? List district name and owner count, ordered by owner count descending. | 14 rows: district_name=Brno - mesto, owner_count=128; district_name... | ✅ | ❌ |
| q_009 | 3 | Which five clients with account owner status have the highest total loan amounts across their owned accounts? Show client id, gender, and total loan amount. | 5 rows: client_id=9340, gender=M, total_loan_amount=590820; client_... | ✅ | ✅ |
| q_010 | 3 | How many running loan contracts that are in good standing are linked to accounts owned by male clients living in the north Bohemia region? | COUNT(DISTINCT l.loan_id) = 18 | ✅ | ✅ |

## Other databases

On a PostgreSQL 18 copy of the bank, run with `--db-url`, chat and agent each scored 9/10 on the dev set, both missing the ambiguous q_008. P50 was 1.07s for chat and 2.34s for the agent, and the two runs cost about $0.008 together. The SQLite scores in this report stand: re-grading every saved query through the new database layer changed no result. MySQL and MariaDB are unit-tested but not run live.

## Golden set (200 questions)

Per-question records for every mode are in `eval/report_golden.json`. Chat mode misses 27 and the agent 21. 16 questions defeat both modes, which points to ambiguous wording rather than a mode's weakness.

| Why an answer was wrong | Chat | Agent |
|---|---|---|
| Extra columns beyond what was asked | 7 | 2 |
| Missing columns the answer key includes | 5 | 7 |
| Right shape, wrong values (wrong filter, join or column) | 10 | 8 |
| Wrong number of rows | 5 | 3 |
| No runnable SQL | 0 | 1 |

Column mismatches are 12 of chat's 27 misses and 9 of the agent's 21, and the strict BIRD metric counts them as wrong. The agent's rule against unasked columns shows: 2 extra-column misses against chat's 7.

## BIRD dev set (human-labelled)

BIRD's own dev questions, with gold SQL written by people, run with `--dataset` (see `src/eval/bird.py` and [evals.md](evals.md)). Graded with BIRD's own metric: the same set of rows, ignoring order and duplicates, with no cap on the answer's rows. Model `glm-5p3-flash`.

**First run (2026-12-09), before any BIRD-specific change.** `bird-100` is the first 100 questions on `financial`, the golden set's database; `bird-1000` is a fixed sample across BIRD's 11 dev databases (999 scored; one gold query takes over 60s). *Lenient* also counts answers with extra columns. $0.92.

| | Baseline | Chat | Agent |
|---|---|---|---|
| Golden set, same database (model-written, for comparison) | 4% | 86% | 90% |
| **bird-100** | 4% | 50% | **55%** |
| bird-100, lenient | 4% | 59% | 63% |
| bird-100 with BIRD's hints | n/a | 56% | 58% |
| **bird-1000 (11 databases)** | 8% | 48% | **51%** |
| bird-1000, lenient | 8% | 56% | 55% |
| bird-1000 P50 / P95 | 1.28s / 2.33s | 0.79s / 1.83s | 1.46s / 3.90s |
| bird-1000 cost per query | $0.00011 | $0.00028 | $0.00043 |

The golden set overstates accuracy by about 35 points on the same database, because a model wrote its questions from the CLI's own briefing and kept only questions its SQL agreed on. About 10 points of the gap is answer shape; BIRD's hints add only 2–6.

## Raising accuracy on BIRD (2026-12-10)

First, every miss was labelled by cause, for free: about 30% were answer shape, many were counting style (BIRD counts rows, our rule counted distinct entities), several BIRD answer keys are wrong, and wrong stored values were rare. It also found two grading gaps (answers cut at 1,000 rows, duplicates counted), so BIRD sets moved to BIRD's own metric. Each change was tried on `bird-dev` (300 questions) and the result kept only if it helped; the chosen setup was then scored once on `bird-holdout` (735 questions never used while iterating). $3.01 for every BIRD run below.

**On `bird-dev`** (correct of 300):

| Step | Chat | Agent | Kept |
|---|---|---|---|
| Starting point | 143 (48%) | 153 (51%) | |
| 1. Answer only what was asked (prompt rule) | **174 (58%)** | 166 (55%) | yes |
| 2. + 4 worked examples from BIRD's training set (other databases) | 178 (59%) | **182 (61%)** | yes |
| 3. + 5 drafts, keep the majority result | 178 (59%), 4× cost | | no |
| 5. Full briefing for schemas up to 64k characters | | `card_games` 11 → 11, `european_football_2` 14 → 14 | no |
| Worked examples from the same database instead | **188 (63%)** | | yes |

**Stronger models on `bird-100`** (chat, worked examples): `kimi-k3` 66 against 62 for `glm-5p3-flash`, at 21× the cost; `deepseek-v4p1-flash` 68 against 68 (same-database examples), at 2× the cost and a 9.5s P95.

**On `bird-holdout`** (735 questions, scored once):

| Setup | Chat | Agent | Chat P50 / P95 | Cost per query, chat / agent |
|---|---|---|---|---|
| Before | 361 (49%) | 380 (52%) | 0.79s / 1.83s | $0.00029 / $0.00044 |
| Shape rule + examples from other databases | 427 (58%) | **449 (61%)** | 0.77s / 1.68s | $0.00036 / $0.00051 |
| Shape rule + examples from the same database | **453 (62%)** | 448 (61%) | 0.79s / 1.65s | $0.00033 / $0.00051 |

**Our own sets with the shape rule** (no examples, as the CLI runs): golden chat 86% → 90%, agent 90% → 90%; follow-up chat 96% → 100%, agent 100%; dev chat 10/10, agent 9/10. No regressions.

## How it was run

Latest run on 2026-11-25 with `glm-5p3-flash` on Fireworks serverless, on the v0.2 code; the whole rerun of all three sets cost about $0.16. Baseline and chat ran 8 questions in parallel and the agent 4, because at 8 the agent's extra requests hit throttling bursts (P95 44.6s; 2–5s when rerun one at a time).

```bash
uv run python -m src.eval.run --set golden     # 200 synthetic questions → eval/report_golden.json
uv run python -m src.eval.run --set followup   # 15 conversations, 46 turns → eval/report_followup.json
uv run python -m src.eval.run --set dev        # 10 given questions → eval/report_dev.json and eval/dev_answers.json
```

## History

| Version | Change | Golden | Follow-ups | P50 | Cost per day |
|---|---|---|---|---|---|
| 0.1 | Chat with the full briefing (dev only: 10/10) | 86% | 96% | 1.07s | $4.14 |
| 0.2 | First agent loop: outline + schema tools | 82% | 93% | 2.31s | $8.09 |
| 0.2 | Agent + previous result's rows in follow-ups | — | 93% (89% without rows) | 1.76s | — |
| 0.2 | Optimized agent loop: full briefing cached, test once, no unasked filters | **90%** | **100%** | 1.80s | $9.09 |
| 0.2 | Any SQL database via SQLAlchemy (`--db-url`), rich CLI; rerun of every set (chat / agent). Dev on PostgreSQL: 9/10 in both | 86% / **90%** | 96% / **100%** | 0.98s / 1.85s | $3.64 / $8.56 |
| 0.3 | BIRD benchmark (`--dataset`); answer-shape rule and worked examples (BIRD held-out: chat 49% → 62%, agent 52% → 61%); five more agent tools, an answer cache and per-question budgets; routed mode (System One) with a web route, not measured yet. Golden and follow-ups rerun with the shape rule | 90% / 90% | 100% / 100% | — | — |

Chat was scored on the golden and follow-up sets after they were built in 0.2. Follow-up scores use the corrected grader, where an `ORDER BY` inside a subquery no longer makes row order count.
