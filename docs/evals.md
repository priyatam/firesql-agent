# Evals

How FireSQL is measured, how each mode scores on every question set, and how the pipeline extends to new sets, modes, models and fine-tuning. Run-by-run numbers are in [reports.md](reports.md); one-line lessons are in [findings.md](findings.md).

## How evals run

![FireSQL eval pipeline: question sets and worked examples feed src/eval/run.py, which answers each question in every mode through Fireworks, runs the predicted and gold SQL on the question's database, grades and measures, and writes eval/report_<set>.json](eval-pipeline.png)

A text-to-SQL answer can run, return a tidy table and still count the wrong thing, so every answer is checked by execution. Every mode answers the same questions as a naive one-line prompt, and each is scored on four numbers together: accuracy, P50 and P95 latency, and cost per query. A gain that doubles the cost or the tail is a trade-off, not a win. The diagram source is [eval-pipeline.dot](eval-pipeline.dot).

```bash
uv run python -m src.eval.run --set dev            # 10 questions, about $0.01
uv run python -m src.eval.run --set golden         # 200 questions, about $0.12
uv run python -m src.eval.run --set followup       # 46 turns, about $0.03
uv run python -m src.eval.bird                     # once: download BIRD's dev set (about 350 MB)
uv run python -m src.eval.run --dataset bird-dev --tag try1   # iterate on BIRD
uv run python -m src.eval.run --dataset bird-holdout          # score once, at the end
uv run python -m src.eval.run --set golden --rescore          # re-grade a saved report, no model calls
```

`--modes` picks the modes, `--model` the Fireworks model under test, `--evidence` adds BIRD's hints, `--examples N --examples-from train|dev|both` adds worked examples, `--drafts N` votes over drafts, and `--limit` and `--workers` size the run.

1. **Answering.** `src/eval/run.py` sends each question through `make_session`, exactly as the CLI does, once per mode: `baseline` (`Convert this question to SQL: {question}`, with no schema and no repair), `chat`, `agent`, `agent-no-rows` (follow-ups only) and `routed`. BIRD questions run on their own database with that database's column notes. Questions run 8 at a time, and the agent's 4, because at 8 its extra requests hit serverless throttling.
2. **Grading (execution accuracy).** The predicted SQL and the gold SQL run on the same read-only database, and the answer is correct when the rows match. Column names don't matter, numbers are rounded, and a query that errors is wrong. Our own sets compare rows with duplicates, and compare order only when the gold query sorts its final result (an `ORDER BY` outside any subquery), with tied rows in any order. BIRD sets use BIRD's own metric: the same set of rows, with no cap on the answer's length. A lenient score that allows extra columns is reported where it matters.
3. **Measuring.** Wall time per question, input, cached and output tokens, model and tool calls, and cost from Fireworks list prices (`PRICES` in `run.py`), projected to 30,000 queries a day.
4. **Reporting.** Each run writes `eval/report_<set>.json`: per question and mode, the SQL, whether it was correct, any error, tokens, cost, timings, the stop reason and the tool trace. The dev set also writes `eval/dev_answers.json`. Running some modes keeps the other modes' saved results, `--tag` keeps an experiment in its own file, and `--rescore` re-runs the saved SQL through the grader for free.

**How the sets were built.**

1. **Dev (10).** Given with the dataset; every gold query was run first to confirm the answer key.
2. **Golden (200).** Written by `src/eval/golden.py` with `kimi-k3` as the teacher. It wrote 289 questions from the database briefing with no SQL, then SQL for each question twice (a third sample broke ties). A question was kept only when its queries ran, returned 1–100 rows and agreed, so ambiguous questions dropped out; 275 were verified and 200 kept (tiers 75 / 65 / 60, set from the gold SQL by a fixed rule). Near-duplicates and questions close to the dev set were removed. It cost $11.27; the default teacher is now `glm-5p3-flash`, with a $2 cap.
3. **Follow-up (15 conversations, 46 turns).** Three or four turns each, from refining a filter to "the third one" or "that year", with every gold query run and checked for ties. Each conversation runs in one session, with the model's own earlier answers as history, and is scored per turn and as a whole. Routed mode opens a new session each turn and replays the earlier questions and SQL into a new agent.
4. **BIRD.** `src/eval/bird.py` downloads BIRD's dev set into `eval/bird/` (git-ignored). `bird-100` is the first 100 `financial` questions; `bird-1000` is a fixed, seeded sample across BIRD's 11 dev databases (999 scored, because one gold query takes over 60s); `bird-dev` is `bird-100` plus 200 others to iterate on; `bird-holdout` is the other 735, scored only once, so prompts are never tuned to the test.
5. **Worked examples.** `src/examples.py` picks the closest solved questions by word overlap, weighted so rare words count more, with no model call. They come from BIRD's training set (69 other databases; `uv run --with remotezip python -m src.eval.bird train`) or from the same database's `bird-dev` questions, never the question being asked.

Check the grader before trusting a score: an `ORDER BY` inside a subquery once made row order count and hid 7 points of follow-up accuracy.

## Results by question set

`glm-5p3-flash`, latest runs. An arrow shows the change from v0.3's answer-shape rule plus worked examples; our own sets use the shape rule only, as the CLI runs.

| Set | Questions | Naive | Chat | Agent | Details |
|---|---|---|---|---|---|
| Dev | 10, given with the dataset (`financial`) | 0/10 | 10/10 | 9/10 | [dev answers](reports.md#dev-questions), [`report_dev.json`](../eval/report_dev.json) |
| Golden | 200, model-written and SQL-verified, 3 tiers (`financial`) | 4% | 86% → 90% | 90% | [golden misses](reports.md#golden-set-200-questions), [`report_golden.json`](../eval/report_golden.json) |
| Follow-up | 46 turns in 15 conversations | n/a | 96% → 100% | 100% | [scorecard](reports.md#scorecard-version-02-latest-run), [`report_followup.json`](../eval/report_followup.json) |
| `bird-100` | 100, human-written (`financial`) | 4% | 50% → 68% | 55% | [BIRD](reports.md#bird-dev-set-human-labelled), [`report_bird-100.json`](../eval/report_bird-100.json); [`kimi-k3`](../eval/report_bird-100-kimi.json), [`deepseek`](../eval/report_bird-100-deepseek.json) |
| `bird-1000` | 999, human-written, 11 databases never tuned on | 8% | 48% | 51% | [BIRD](reports.md#bird-dev-set-human-labelled), [`report_bird-1000.json`](../eval/report_bird-1000.json) |
| `bird-dev` | 300 of those, to iterate on | — | 48% → 63% | 51% → 61% | [each step](reports.md#raising-accuracy-on-bird-2026-12-10) |
| `bird-holdout` | the other 735, scored once | 8% | 49% → **62%** | 52% → **61%** | [holdout](reports.md#raising-accuracy-on-bird-2026-12-10) |

Chat runs at a 0.98s P50 and $3.64 a day at 30,000 queries on golden, against 1.85s and $8.56 for the agent; on `bird-holdout` it matches the agent at 64% of its cost. The model-written golden set flatters the system: on the same database, BIRD's human questions score about 35 points lower, so BIRD is the benchmark and golden is the regression check. The cheap wins were the shape rule and worked examples, best from the same database. Voting and bigger models added little, because the remaining errors are systematic. Routed mode (v0.3) is wired into the harness but not run yet. Only the latest report per set is kept in `eval/`; the per-step `bird-dev` and `bird-holdout` reports are in commit `9d19954`.

## Extending the pipeline

Every set, mode and model goes through one harness, so each change is measured the same way as everything before it.

1. **A new question set.** A JSON list of questions with gold SQL goes in `QUESTION_SETS` in `src/eval/run.py`, or as a BIRD-format `--dataset` in `src/eval/bird.py`. For a new database, `src/eval/golden.py` writes a verified set the same way the golden set was built. The analysts' set from a pilot plugs in the same way and becomes the ship gate.
2. **A new mode or model.** A mode behind `make_session` is scored once it is in `MODE_SETTINGS`; routed mode already is. `--model` takes any Fireworks model ID, and `--tag` keeps each run next to the others for comparison.
3. **Fine-tuning.** The same pieces become the training loop. Training pairs are questions with SQL whose rows are known to be right: BIRD's 9,428 training pairs, the generated sets, and corrections from real use. The execution grader doubles as the reward for reinforcement fine-tuning: matching rows earn it, and failed, unsafe or slow queries lose it. A LoRA tuned on Fireworks gets its own model ID, so it is scored with `--model <id>` on `bird-holdout` and the analysts' set, which are never trained on. It ships only if it beats the current model with no worse latency, cost or follow-ups. Analyst-verified examples come first, because same-database examples already beat cross-database ones by 3 points with no training. See [Appendix A](solution.md#appendix-a-fine-tuning-roadmap).
