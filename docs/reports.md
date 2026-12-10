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

## Scorecard (version 0.3, latest run)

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

Accuracy, latency and cost are from the golden set; follow-ups from the follow-up set. All runs are from 2026-11-25 on the v0.3 code, and accuracy matches the v0.2 run (86% and 90%). GPT-5.5 would cost $105–424 a day for the same prompts.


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

BIRD's own dev questions, with gold SQL written by people, run with `--dataset bird-100|bird-1000` (see `src/bird.py`). `bird-100` is the first 100 questions on `financial`, the same database as the golden set. `bird-1000` is a fixed sample of 1,000 across BIRD's 11 dev databases; one gold query took over 60s and was skipped, so 999 are scored. Questions go to the model without BIRD's hints unless `--evidence` is set. *Lenient* re-grades the same answers counting extra or reordered columns as correct (strict is BIRD's metric). Model `glm-5p3-flash`, run 2026-12-09, $0.92 for all three runs.

| | Baseline | Chat | Agent |
|---|---|---|---|
| Golden set, same database (model-written, for comparison) | 8% | 86% | 90% |
| **bird-100, strict** | 4% | 49% | **54%** |
| bird-100, lenient | 4% | 59% | 63% |
| bird-100 with BIRD's hints, strict / lenient | n/a | 55% / 66% | 56% / 68% |
| **bird-1000 (11 databases), strict** | 7% | 44% | **47%** |
| bird-1000, lenient | 8% | 56% | 55% |
| bird-1000 tier 1 / 2 / 3 | 9% · 3% · 4% | 50% · 35% · 37% | 53% · 38% · 36% |
| bird-1000 P50 / P95 | 1.28s / 2.33s | 0.79s / 1.83s | 1.46s / 3.90s |
| bird-1000 cost per query | $0.00011 | $0.00028 | $0.00043 |

By database (bird-1000, strict, chat / agent): superhero 75% / 79%, toxicology 63% / 55%, student_club 54% / 55%, california_schools 43% / 49%, codebase_community 45% / 50%, financial 45% / 48%, european_football_2 45% / 45%, debit_card_specializing 44% / 47%, formula_1 36% / 38%, card_games 28% / 34%, thrombosis_prediction 21% / 29%. `card_games` and `european_football_2` have briefings over 40k characters, so the agent gets the outline and uses its tools.

**What it shows.** The golden set overstates accuracy by about 35 points on the same database. A model wrote its questions from the same briefing the CLI uses, and kept only questions its own SQL samples agreed on, so ambiguous or oddly phrased questions dropped out. About 10 points of the gap is answer shape: right rows, different columns. BIRD's hints add only 2–6 points strict, because the briefing already carries most value knowledge; the rest are misread questions and BIRD's own answer-key quirks. The agent's lead shrinks to 3–5 points strict and disappears lenient on bird-1000, at 1.6× chat's cost and a 3.9s P95. Grounding still carries over to unseen databases: 44–47% against 7% for the naive prompt, in the range BIRD reported for GPT-4 with hints (55%, see the [BIRD appendix](solution.md#appendix-b-the-bird-benchmark)), on different questions and at $0.0003–0.0004 a query.

## How it was run

Latest run on 2026-11-25 with `glm-5p3-flash` on Fireworks serverless, on the v0.3 code; the whole rerun of all three sets cost about $0.16. Baseline and chat ran 8 questions in parallel and the agent 4, because at 8 the agent's extra requests hit throttling bursts (P95 44.6s; 2–5s when rerun one at a time).

```bash
uv run python -m src.eval --set golden     # 200 synthetic questions → eval/report_golden.json
uv run python -m src.eval --set followup   # 15 conversations, 46 turns → eval/report_followup.json
uv run python -m src.eval --set dev        # 10 given questions → eval/report_dev.json and eval/dev_answers.json
```

## History

| Version | Change | Golden | Follow-ups | P50 | Cost per day |
|---|---|---|---|---|---|
| 0.1 | Chat with the full briefing (dev only: 10/10) | 86% | 96% | 1.07s | $4.14 |
| 0.2 | First agent loop: outline + schema tools | 82% | 93% | 2.31s | $8.09 |
| 0.2 | Agent + previous result's rows in follow-ups | — | 93% (89% without rows) | 1.76s | — |
| 0.2 | Optimized agent loop: full briefing cached, test once, no unasked filters | **90%** | **100%** | 1.80s | $9.09 |
| 0.3 | Any SQL database via SQLAlchemy (`--db-url`), rich CLI; rerun of every set (chat / agent). Dev on PostgreSQL: 9/10 in both | 86% / **90%** | 96% / **100%** | 0.98s / 1.85s | $3.64 / $8.56 |

Chat was scored on the golden and follow-up sets after they were built in 0.2. Follow-up scores use the corrected grader, where an `ORDER BY` inside a subquery no longer makes row order count.
