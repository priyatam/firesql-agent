"""Agent mode: a Strands agent on Fireworks that writes SQL, tests it with tools, and returns a Turn.

This module owns the agent loop and its tool surface: the prompt, the tool names and descriptions the model
reads, the per-question limits, and the final run of the SQL. The tools are thin adapters: schema knowledge
lives in context.py and every database query in db.py, so a new tool is a few lines here.

One fixed path: prompt -> write SQL -> test it once with run_sql -> final {reasoning, sql}, which this module
guards and runs itself, so agent mode returns the same Turn as chat mode. While the full briefing fits
(MAX_BRIEFING_CHARS) it sits in the cached system prompt; larger schemas get the outline, and the agent
fetches column notes and values with tools. The loop also stops when the tested query returns rows, when
the agent asks the user, or when a budget or a repeated tool call says so. Each Turn records why, and a
trace of the tool calls.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy.engine import Engine
from strands import Agent, tool
from strands.hooks.events import (
    AfterToolCallEvent,
    AfterToolsEvent,
    BeforeModelCallEvent,
    BeforeToolCallEvent,
)
from strands.models.openai import OpenAIModel
from strands.types.agent import Limits

from src import db
from src.chat import (
    Config,
    ReplyError,
    SQLReply,
    Step,
    Turn,
    declined_turn,
    for_dialect,
    guard_sql,
)
from src.context import (
    ColumnHit,
    Table,
    ValueMatch,
    extra_notes,
    find_table,
    qualified,
    render_briefing,
    render_outline,
    render_table,
    with_extra_notes,
)
from src.context import find_columns as search_columns
from src.context import match_value as search_values
from src.fireworks import Usage

BASE_URL = "https://api.fireworks.ai/inference/v1"
# Strands warns on every call that it drops the model's reasoning text between turns; that is expected here.
logging.getLogger("strands.models.openai").setLevel(logging.ERROR)
TOOL_ROWS = 20  # rows a tool shows the model; the final answer is not capped by this
MAX_BRIEFING_CHARS = 40_000  # above this, the prompt gets the outline and the agent uses describe_table
HUGE_ROW_ESTIMATE = 100_000  # explain_sql: a plan that expects at least this many rows is flagged
SIMILAR_LIMIT = 3
BAG = "firesql"  # key in Strands' invocation_state; the value is this question's trace bag
ROW_COUNT = re.compile(r"\((\d+) rows?\b")
WORD = re.compile(r"[a-z0-9]+")
LIMIT_STOPS = {"limit_turns": "max_turns", "limit_total_tokens": "max_tokens", "limit_output_tokens": "max_tokens", "max_tokens": "max_tokens"}
BUDGET_STOPS = ("max_turns", "max_tokens", "max_seconds", "repeated_tool")
STOP_TEXT = {
    "max_turns": "Stopped: the model-call budget for this question ran out.",
    "max_tokens": "Stopped: the token budget for this question ran out.",
    "max_seconds": "Stopped: the time budget for this question ran out.",
    "repeated_tool": "Stopped: the same tool call was repeated.",
}

SYSTEM_PROMPT = """\
You are a careful data analyst answering questions about a SQLite database by writing ONE \
read-only query. You have tools; use them, then give the final query.

How to work:
The schema below answers most questions with no tool call. Call a tool only for what it cannot \
show: a missing table, an unseen value, a slow plan, or an ambiguous request.
- find_columns(terms) when a word is not a table or column name.
- match_value(column, text) when the user says a word such as "weekly" or "Prague" and the column stores a code.
- explain_sql(sql) before a query on a large table. Rewrite it when the plan is a full scan or a huge row estimate.
- similar_examples(question) on a non-trivial question, for up to 3 verified question/SQL pairs.
- ask_user(question) when two readings are both reasonable. That ends your turn; do not guess.
- describe_table, sample_values or list_tables only when notes or values are not shown.
Test the query once with run_sql. Stop when it returns rows. Do not repeat an identical tool call.
Finish with the final query as {"reasoning": "<one or two short sentences>", "sql": "<query>"}.
If the message is not a question about this data (gibberish, a greeting, an unrelated request), don't call \
tools: finish with "sql" as an empty string and say why in "reasoning". Never repeat the previous query unless asked.

Rules:
- Use only tables and columns that exist. Never invent names.
- Apply only the conditions the question states. Don't narrow it with a status, type or category \
it doesn't mention: "loans" means all loans, "standing orders" means all orders.
- Answer exactly what is asked, nothing more: for "which/who/what X" return only X, not the value you ranked \
or filtered by; for "how many" return one number; for "list A and B" return A and B, in that order. Never add \
helper columns such as counts, scores, ids or names that the question did not ask for.
- SQLite dialect. Double-quote identifiers that are SQL keywords, e.g. the table "order".
- Filter on exact stored values (codes such as 'POPLATEK TYDNE'), not English words.
- Dates are text 'YYYY-MM-DD'; use strftime('%Y', col) or string comparisons.
- When counting entities reached through joins, use COUNT(DISTINCT ...).
- ORDER BY for top/most/least, LIMIT for top N.
- For follow-up questions, build on the previous query. The previous result is shown above the question; \
when the question refers to it ("those", "the third one", "that year"), use the values it shows.

# Database
"""


class AgentUsage(BaseModel):
    """Strands' running totals, read before and after a question."""

    model_config = ConfigDict(frozen=True)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    tool_calls: int = 0
    cycles: int = 0


def build_model(cfg: Config, api_key: str) -> OpenAIModel:
    params: dict[str, Any] = {"temperature": 0.0, "max_tokens": 2048}
    if cfg.reasoning_effort:
        params["reasoning_effort"] = cfg.reasoning_effort
    client_args: dict[str, Any] = {"api_key": api_key, "base_url": BASE_URL}
    if cfg.cache_key:
        client_args["default_headers"] = {"x-session-affinity": cfg.cache_key}
    return OpenAIModel(client_args=client_args, model_id=cfg.model, params=params)


def build_tools(tables: tuple[Table, ...], engine: Engine, cfg: Config, examples: tuple[Example, ...] = ()) -> list:
    """Read-only tools. Strands runs tools on worker threads; the engine hands each call its own connection."""
    search_tables = with_extra_notes(tables, extra_notes())

    @tool
    def list_tables() -> str:
        """List every table with its row count, columns and joins."""
        return render_outline(tables)

    @tool
    def describe_table(table: str) -> str:
        """Column meanings, notes, stored formats and the full list of values for coded columns of one table."""
        t = find_table(tables, table)
        return render_table(t) if t else f"No table named {table!r}. Tables: {', '.join(qualified(t) for t in tables)}"

    @tool
    def sample_values(table: str, column: str, limit: int = 20) -> str:
        """The most common distinct stored values of one column, with counts."""
        t = find_table(tables, table)
        if t is None or column not in {c.name for c in t.columns}:
            return f"No column {column!r} in table {table!r}."
        rows = db.top_values(engine, t.name, column, schema=t.schema_name, limit=limit, timeout_s=cfg.sql_timeout_s)
        return "\n".join(f"{v!r}: {n:,}" for v, n in rows)

    @tool(name="run_sql")
    def run_sql_tool(sql: str) -> str:
        """Run one read-only SELECT and see the first rows, or the error. Use it to test your query."""
        try:
            columns, rows, truncated = db.query(engine, guard_sql(sql), timeout_s=cfg.sql_timeout_s, max_rows=TOOL_ROWS)
        except (ReplyError, db.QueryError) as exc:
            return f"Error: {exc}"
        more = " (more rows not shown)" if truncated else ""
        return "\n".join([" | ".join(columns), *(" | ".join(map(str, r)) for r in rows)]) + f"\n({len(rows)} rows{more})"

    @tool
    def find_columns(terms: str) -> str:
        """Search names, notes and coded values for a word that is not itself a table or column name."""
        return render_column_hits(search_columns(search_tables, terms))

    @tool
    def match_value(column: str, text: str) -> str:
        """Match a user's word, such as weekly or Prague, to the codes stored in one column."""
        return render_matches(search_values(search_tables, column, text))

    @tool
    def explain_sql(sql: str) -> str:
        """Show the query plan. Flags a full scan or a huge row estimate so you can rewrite before running it."""
        try:
            columns, rows = db.explain(engine, guard_sql(sql), timeout_s=cfg.sql_timeout_s)
        except (ReplyError, db.QueryError) as exc:
            return f"Error: {exc}"
        return render_plan(read_plan(cfg.dialect, columns, rows))

    @tool(name="similar_examples")
    def similar_examples(question: str) -> str:
        """Return up to 3 verified question/SQL pairs closest to this question."""
        return render_examples(closest_examples(question, examples))

    @tool
    def ask_user(question: str) -> str:
        """Ask one clarifying question when two readings are both reasonable. This ends the turn."""
        return f"Asking the user: {question}\n(0 rows)"

    return [list_tables, describe_table, sample_values, run_sql_tool, find_columns, match_value, explain_sql, similar_examples, ask_user]


def build_agent(
    tables: tuple[Table, ...], engine: Engine, cfg: Config, api_key: str, examples: tuple[Example, ...] = ()
) -> Agent:
    """One agent per conversation; it keeps its own message history for follow-ups."""
    agent = Agent(
        model=build_model(cfg, api_key),
        system_prompt=for_dialect(SYSTEM_PROMPT, cfg.dialect) + schema_for_prompt(tables),
        tools=build_tools(tables, engine, cfg, examples),
        callback_handler=None,
    )
    agent.add_hook(before_model)
    agent.add_hook(before_tool)
    agent.add_hook(after_tool)
    agent.add_hook(after_tools)
    return agent


def schema_for_prompt(tables: tuple[Table, ...]) -> str:
    """The full briefing while it fits (it is cached, so it is cheap); otherwise the compact outline."""
    briefing = render_briefing(tables)
    return briefing if len(briefing) <= MAX_BRIEFING_CHARS else render_outline(tables)


def usage_snapshot(agent: Agent) -> AgentUsage:
    metrics = agent.event_loop_metrics
    usage = metrics.accumulated_usage or {}
    return AgentUsage(
        input_tokens=usage.get("inputTokens", 0),
        output_tokens=usage.get("outputTokens", 0),
        cached_tokens=usage.get("cacheReadInputTokens", 0),
        tool_calls=sum(m.call_count for m in (metrics.tool_metrics or {}).values()),
        cycles=metrics.cycle_count,
    )


def earlier_sql(history: tuple[Turn, ...]) -> str:
    """Successful earlier questions and the SQL that answered them, oldest first. Failed turns are left out."""
    turns = [turn for turn in history if turn.ok and turn.sql.strip()]
    if not turns:
        return ""
    lines = [f"Question: {turn.question}\nSQL: {turn.sql}" for turn in turns]
    return "Earlier questions and SQL:\n" + "\n\n".join(lines)


def previous_result(history: tuple[Turn, ...], max_rows: int) -> str:
    """Rows of the last answer, so a follow-up can refer to them ("the third one"). Empty when they would not help."""
    last = history[-1] if history else None
    if max_rows <= 0 or last is None or not last.ok:
        return ""
    shown = last.rows[:max_rows]
    more = f" (first {len(shown)} of {len(last.rows)} rows)" if len(last.rows) > len(shown) else ""
    table = "\n".join([" | ".join(last.columns), *(" | ".join(map(str, r)) for r in shown)])
    return f"Result of the previous query{more}:\n{table}"


def followup_prompt(question: str, history: tuple[Turn, ...], max_rows: int, *, remembered: bool) -> str:
    """The question, plus the context this session does not already have.

    `remembered` is true when this Strands agent already ran the earlier turns: only the previous
    result's rows are added. Routed mode opens a new agent per turn, so `remembered` is false and
    the earlier questions and SQL are replayed from `history` first. Chat replays that SQL in its own messages.
    """
    parts = []
    if not remembered:
        sql = earlier_sql(history)
        if sql:
            parts.append(sql)
    rows = previous_result(history, max_rows)
    if rows:
        parts.append(rows)
    if not parts:
        return question
    return "\n\n".join(parts) + f"\n\nQuestion: {question}"


def answer_with_agent(
    agent: Agent,
    question: str,
    *,
    history: tuple[Turn, ...] = (),
    engine: Engine,
    cfg: Config,
    call: Callable[[Agent, str], Any] | None = None,
    shown: str = "",
) -> Turn:
    """Answer one question in agent mode. `call` is injectable so tests never reach the model."""
    start, before = time.perf_counter(), usage_snapshot(agent)
    bag = new_bag(start, cfg.max_seconds)
    invoke = call or _invoke(limits_for(cfg), bag, cfg)
    sql, error, declined, result = "", None, None, None
    try:
        result = invoke(agent, shown + followup_prompt(
            question, history, cfg.history_rows, remembered=bool(agent.messages),
        ))
        if bag["stop"][:1] == ["rows"] and bag["tested_sql"]:
            sql = guard_sql(bag["tested_sql"][-1])
        else:
            reply = getattr(result, "structured_output", None)
            if not isinstance(reply, SQLReply):
                raise ReplyError("the agent finished without a final query")
            if not reply.sql.strip():
                declined = reply
            else:
                sql = guard_sql(reply.sql)
    except Exception as exc:  # noqa: BLE001  limit or structured-output failure: report it as the turn's error
        error = f"{type(exc).__name__}: {exc}" if not isinstance(exc, ReplyError) else str(exc)
    llm_s = time.perf_counter() - start
    after = usage_snapshot(agent)
    usage = Usage(
        prompt_tokens=after.input_tokens - before.input_tokens,
        completion_tokens=after.output_tokens - before.output_tokens,
        cached_tokens=after.cached_tokens - before.cached_tokens,
    )
    tool_calls, cycles = after.tool_calls - before.tool_calls, after.cycles - before.cycles
    elapsed = time.perf_counter() - start
    trace = tuple(bag["steps"])
    strands_stop = getattr(result, "stop_reason", None) if result is not None else None
    reason = stop_for(
        hook=bag["stop"][-1] if bag["stop"] else "",
        strands=strands_stop if isinstance(strands_stop, str) else None,
        elapsed_s=elapsed,
        max_seconds=cfg.max_seconds,
        declined=declined is not None,
        failed=error is not None and not sql,
        have_sql=bool(sql),
        have_rows=False,
    )

    def finish(**update: Any) -> Turn:
        return Turn(
            question=question, attempts=cycles, usage=usage, tool_calls=tool_calls, llm_s=llm_s, trace=trace,
            total_s=time.perf_counter() - start, **update,
        )  # fmt: skip

    if reason == "ask_user":
        return finish(sql="", clarification=bag["ask"][-1] if bag["ask"] else "", stop_reason=reason)
    if reason in BUDGET_STOPS:
        return finish(sql=sql, error=STOP_TEXT[reason], stop_reason=reason)
    if declined is not None:
        return declined_turn(
            question, declined, attempts=cycles, usage=usage, llm_s=llm_s, start=start, tool_calls=tool_calls, trace=trace
        )
    if error:
        return finish(sql=sql, error=error, stop_reason="error")
    sql_start = time.perf_counter()
    try:
        columns, rows, truncated = db.query(engine, sql, timeout_s=cfg.sql_timeout_s, max_rows=cfg.max_rows)
    except db.QueryError as exc:
        return finish(sql=sql, error=str(exc), stop_reason="error", sql_s=time.perf_counter() - sql_start)
    return finish(
        sql=sql, columns=columns, rows=rows, truncated=truncated,
        stop_reason="rows" if rows or bag["stop"][:1] == ["rows"] else "answer",
        sql_s=time.perf_counter() - sql_start,
    )


class Example(BaseModel):
    """One verified question and the SQL that answered it."""

    model_config = ConfigDict(frozen=True)
    question: str
    sql: str


class PlanNote(BaseModel):
    """What explain_sql tells the agent about a plan."""

    model_config = ConfigDict(frozen=True)
    full_scan: bool
    huge: bool
    row_estimate: int | None
    text: str


def limits_for(cfg: Config) -> Limits:
    """Strands' per-question caps: model calls and total tokens. Wall time is checked in the hooks."""
    return Limits(turns=cfg.max_turns, total_tokens=cfg.max_tokens, structured_output_attempts=2)


def new_bag(started: float, max_seconds: float) -> dict[str, Any]:
    """The list Strands' hooks append to for one question. Frozen steps are copied onto the Turn."""
    return {"started": started, "max_seconds": max_seconds, "steps": [], "seen": [], "stop": [], "tested_sql": [], "ask": []}


def stop_for(
    *,
    hook: str,
    strands: str | None,
    elapsed_s: float,
    max_seconds: float,
    declined: bool,
    failed: bool,
    have_sql: bool,
    have_rows: bool,
) -> str:
    """Why this question stopped. A budget or a question to the user wins over a finished query."""
    if hook == "ask_user":
        return "ask_user"
    mapped = LIMIT_STOPS.get(strands or "")
    if mapped:
        return mapped
    if hook == "max_seconds" or (elapsed_s >= max_seconds and not have_sql and not declined):
        return "max_seconds"
    if hook == "repeated_tool" and not have_sql:
        return "repeated_tool"
    if declined:
        return "declined"
    if failed and not have_sql:
        return "error"
    if hook == "rows" or have_rows:
        return "rows"
    if have_sql:
        return "answer"
    return "error"


def closest_examples(question: str, examples: tuple[Example, ...], n: int = SIMILAR_LIMIT) -> tuple[Example, ...]:
    """The n examples with the most word overlap, earliest first on a tie. No overlap, no example."""
    ranked = sorted(((_overlap(question, item.question), i, item) for i, item in enumerate(examples)), key=lambda row: (-row[0], row[1]))
    return tuple(item for score, _, item in ranked[:n] if score > 0)


def read_plan(dialect_name: str, columns: tuple[str, ...], rows: tuple[tuple, ...]) -> PlanNote:
    """Flag a full scan, and a row estimate at or above HUGE_ROW_ESTIMATE, in a planner's output."""
    text = "\n".join(" | ".join("" if value is None else str(value) for value in row) for row in rows)
    names = tuple(name.lower() for name in columns)
    full, estimate = False, None
    if dialect_name == "sqlite":
        for row in rows:
            detail = str(row[-1]) if row else ""
            if re.search(r"\bSCAN\b", detail) and not re.search(r"USING (COVERING )?INDEX", detail):
                full = True
    elif dialect_name == "postgresql":
        full = bool(re.search(r"\bSeq Scan\b", text))
        found = [int(n) for n in re.findall(r"\brows=(\d+)", text)]
        estimate = max(found) if found else None
    else:
        type_at = names.index("type") if "type" in names else None
        rows_at = names.index("rows") if "rows" in names else None
        estimates = []
        for row in rows:
            if type_at is not None and str(row[type_at]).upper() == "ALL":
                full = True
            if rows_at is not None and row[rows_at] is not None:
                try:
                    estimates.append(int(row[rows_at]))
                except (TypeError, ValueError):
                    pass
        estimate = max(estimates) if estimates else None
    huge = estimate is not None and estimate >= HUGE_ROW_ESTIMATE
    return PlanNote(full_scan=full, huge=huge, row_estimate=estimate, text=text)


def before_model(event: BeforeModelCallEvent) -> None:
    bag = _bag(event.invocation_state)
    if bag is not None and _over_time(bag):
        event.cancel = STOP_TEXT["max_seconds"]
        _remember(bag, "max_seconds")


def before_tool(event: BeforeToolCallEvent) -> None:
    bag = _bag(event.invocation_state)
    if bag is None:
        return
    if _over_time(bag):
        event.cancel_tool = STOP_TEXT["max_seconds"]
        _remember(bag, "max_seconds")
        return
    signature = tool_signature(event.tool_use)
    if signature in bag["seen"]:
        event.cancel_tool = STOP_TEXT["repeated_tool"]
        _remember(bag, "repeated_tool")
        return
    bag["seen"].append(signature)


def after_tool(event: AfterToolCallEvent) -> None:
    bag = _bag(event.invocation_state)
    if bag is None:
        return
    use = event.tool_use if isinstance(event.tool_use, dict) else {}
    text = result_text(event.result)
    name = str(use.get("name", ""))
    bag["steps"].append(Step(
        tool=name, arguments=step_arguments(use.get("input")), rows=rows_in(text),
        milliseconds=round((event.duration or 0.0) * 1000, 3),
    ))
    if name == "ask_user":
        question = str((use.get("input") or {}).get("question", "")).strip()
        bag["ask"].append(question or text)
        _remember(bag, "ask_user", force=True)
        return
    if name == "run_sql" and _plausible(text):
        sql = str((use.get("input") or {}).get("sql", "")).strip()
        if sql:
            bag["tested_sql"].append(sql)
            _remember(bag, "rows")


def after_tools(event: AfterToolsEvent) -> None:
    bag = _bag(event.invocation_state)
    if bag is not None and bag["stop"]:
        event.end_turn = True


def tool_signature(tool_use: object) -> str:
    use = tool_use if isinstance(tool_use, dict) else {}
    args = step_arguments(use.get("input"))
    return str(use.get("name", "")) + " " + " ".join(f"{key}={value}" for key, value in args)


def step_arguments(raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, dict):
        return ()
    return tuple(sorted((str(key), str(value)) for key, value in raw.items()))


def result_text(result: object) -> str:
    if isinstance(result, Exception):
        return f"Error: {result}"
    content = result.get("content") if isinstance(result, dict) else getattr(result, "content", ())
    parts = []
    for block in content or ():
        if isinstance(block, dict) and block.get("text"):
            parts.append(str(block["text"]))
        elif isinstance(block, str):
            parts.append(block)
    return "\n".join(parts)


def _plausible(text: str) -> bool:
    """True when run_sql printed a row count and that count is at least one. Errors are not plausible."""
    found = ROW_COUNT.findall(text)
    return bool(found) and int(found[-1]) > 0 and not text.startswith("Error:")


def rows_in(text: str) -> int:
    found = ROW_COUNT.findall(text)
    if found:
        return int(found[-1])
    if text.startswith("Error:"):
        return 0
    return sum(1 for line in text.splitlines() if line.strip())


def render_column_hits(hits: tuple[ColumnHit, ...]) -> str:
    if not hits:
        return _counted("No columns matched.", 0)
    lines = [f"{hit.table}.{hit.column or '*'} [{hit.where}] {hit.text}" for hit in hits]
    return _counted("\n".join(lines), len(hits))


def render_matches(matches: tuple[ValueMatch, ...]) -> str:
    if not matches:
        return _counted("No stored value matched.", 0)
    lines = [f"{item.table}.{item.column} = {item.value!r} ({item.score:.2f})" for item in matches]
    return _counted("\n".join(lines), len(matches))


def render_plan(note: PlanNote) -> str:
    flags = []
    if note.full_scan:
        flags.append("full scan")
    if note.huge:
        flags.append(f"huge row estimate {note.row_estimate}")
    head = "flags: " + (", ".join(flags) if flags else "none")
    body = f"{head}\n{note.text}" if note.text else head
    count = len(note.text.splitlines()) if note.text else 0
    return _counted(body, count)


def render_examples(examples: tuple[Example, ...]) -> str:
    if not examples:
        return _counted("No verified examples.", 0)
    lines = [f"Q: {item.question}\nSQL: {item.sql}" for item in examples]
    return _counted("\n\n".join(lines), len(examples))


def _invoke(limits: Limits, bag: dict[str, Any], cfg: Config) -> Callable[[Agent, str], Any]:
    def call(agent: Agent, question: str) -> Any:
        cancel = threading.Event()
        timer = threading.Timer(max(cfg.max_seconds, 0.001), cancel.set)
        timer.daemon = True
        timer.start()
        try:
            return agent(
                question,
                structured_output_model=SQLReply,
                limits=limits,
                invocation_state={BAG: bag},
                cancel_signal=cancel,
            )
        finally:
            timer.cancel()

    return call


def _bag(state: object) -> dict[str, Any] | None:
    if not isinstance(state, dict):
        return None
    bag = state.get(BAG)
    return bag if isinstance(bag, dict) else None


def _over_time(bag: dict[str, Any]) -> bool:
    return time.perf_counter() - bag["started"] >= bag["max_seconds"]


def _remember(bag: dict[str, Any], reason: str, *, force: bool = False) -> None:
    if force:
        bag["stop"][:] = [reason]
    elif not bag["stop"]:
        bag["stop"].append(reason)


def _counted(body: str, n: int) -> str:
    return f"{body}\n({n} rows)"


def _overlap(a: str, b: str) -> float:
    left, right = set(WORD.findall(a.casefold())), set(WORD.findall(b.casefold()))
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)
