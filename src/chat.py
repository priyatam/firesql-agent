"""Chat mode (v0.1): question (+ conversation) -> one LLM call -> SQL -> rows, with one repair attempt.

Pipeline: build messages -> ask the model for {reasoning, sql} -> check it is read-only
-> run it -> on any failure, send the error back once and retry.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.engine import Engine

from src import db, examples, fireworks
from src.context import Table, render_briefing, schema_key
from src.fireworks import Message, Usage

DEFAULT_MODEL = "accounts/fireworks/models/glm-5p3-flash"
MAX_QUESTION_TOKENS = 200_000  # input + output per question; above what one question uses today
MAX_QUESTION_SECONDS = 120.0  # wall time per question; the SQL limit is 15s, and the agent may retry

SYSTEM_PROMPT = """\
You are a careful data analyst. Write ONE read-only SQLite query that answers the user's \
question, using only the tables and columns described below.

Rules:
- Use only the tables and columns listed. Never invent names.
- SQLite dialect. Double-quote identifiers that are SQL keywords, e.g. the table "order".
- Filter on the exact stored values listed under "all values" (codes such as 'POPLATEK TYDNE'), \
using the notes to map the question's words to codes.
- Dates are stored as text 'YYYY-MM-DD'; use strftime('%Y', col) or string comparisons.
- Columns marked "numbers stored as TEXT" must be CAST before comparing or doing math.
- When counting entities reached through joins, use COUNT(DISTINCT ...) to avoid double counting.
- Answer exactly what is asked, nothing more: for "which/who/what X" return only X, not the value you ranked \
or filtered by; for "how many" return one number; for "list A and B" return A and B, in that order. Never add \
helper columns such as counts, scores, ids or names that the question did not ask for.
- Use ORDER BY for "top/most/least" questions and LIMIT for "top N".
- For follow-up questions, build on the previous query.
- If the message is not a question about this data (gibberish, a greeting, an unrelated request), \
reply with "sql" as an empty string and say why in "reasoning". Never repeat the previous query unless asked.

Reply as JSON: {"reasoning": "<one or two short sentences>", "sql": "<the query>"}

# Database
"""

READ_ONLY_START = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)
WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum|into|grant|revoke|truncate|merge|copy|lock|call)\b",
    re.IGNORECASE,
)
# The SQLite wording in the prompts is swapped for the connected database's (see for_dialect).
DIALECTS = {
    "sqlite": ("SQLite", "", ""),
    "postgresql": (
        "PostgreSQL",
        'PostgreSQL dialect. Double-quote identifiers that are SQL keywords or mixed case, e.g. the table "order".',
        "For dates use EXTRACT(YEAR FROM col) or ranges such as col >= '1997-01-01'; CAST text before comparing it as a number or date.",
    ),
    "mysql": (
        "MySQL",
        'MySQL dialect with ANSI_QUOTES: double-quote identifiers that are SQL keywords, e.g. the table "order"; single-quote strings.',
        "For dates use YEAR(col) or ranges such as col >= '1997-01-01'.",
    ),
    "mariadb": (
        "MariaDB",
        'MariaDB dialect with ANSI_QUOTES: double-quote identifiers that are SQL keywords, e.g. the table "order"; single-quote strings.',
        "For dates use YEAR(col) or ranges such as col >= '1997-01-01'.",
    ),
}
STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")


class SQLReply(BaseModel):
    """The model's structured reply."""

    model_config = ConfigDict(frozen=True)
    reasoning: str = ""
    sql: str


REPLY_FORMAT = fireworks.json_schema_format("sql_reply", SQLReply.model_json_schema())


NOT_A_QUESTION = "That doesn't look like a question about this database"


class ReplyError(ValueError):
    """The model's reply could not be used (bad JSON, cut off, or not a safe query)."""


class Config(BaseModel):
    model_config = ConfigDict(frozen=True)
    model: str = DEFAULT_MODEL
    mode: Literal["chat", "agent", "routed", "web"] = "chat"  # v0.1, v0.2, v0.3 per-question routing, or web (set by routing)
    reasoning_effort: str | None = "low"
    max_repairs: int = 1
    history_turns: int = 3
    history_rows: int = 10  # agent mode: rows of the previous result shown with a follow-up (0 = none)
    max_rows: int = 1000
    sql_timeout_s: float = 15.0
    max_turns: int = 8  # model calls per question
    max_tokens: int = MAX_QUESTION_TOKENS  # input + output tokens per question
    max_seconds: float = MAX_QUESTION_SECONDS  # wall time per question
    cache_key: str | None = None  # session affinity for the prompt cache; set per database by make_session
    schema_fingerprint: str | None = None  # answer cache; set by make_session from schema_key
    dialect: str = "sqlite"  # the connected database; set by make_session
    examples_k: int = 0  # worked examples shown with each question (0 = none); see examples.py
    examples_path: str = ""  # their corpus, a JSON list in BIRD's format
    drafts: int = 1  # chat mode: write this many queries and return the result most of them agree on
    draft_temperature: float = 0.7  # randomness for every draft after the first


class Step(BaseModel):
    """One tool call: what ran, the arguments, how many rows it showed, and how long it took."""

    model_config = ConfigDict(frozen=True)
    tool: str
    arguments: tuple[tuple[str, str], ...] = ()
    rows: int = 0
    milliseconds: float = 0.0


class Turn(BaseModel):
    model_config = ConfigDict(frozen=True)
    question: str
    sql: str
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[Any, ...], ...] = ()
    truncated: bool = False
    error: str | None = None
    attempts: int = 1
    usage: Usage = Usage()
    tool_calls: int = 0  # agent mode only
    declined: bool = False  # the model judged the message not a question about the data
    clarification: str = ""  # set when the agent asks the user instead of guessing
    stop_reason: str = ""  # why this question stopped: rows, declined, ask_user, a budget, cache, error
    trace: tuple[Step, ...] = ()
    llm_s: float = 0.0
    sql_s: float = 0.0
    total_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None and not self.clarification


def answer(
    question: str,
    *,
    history: tuple[Turn, ...],
    engine: Engine,
    briefing: str,
    cfg: Config,
    api_key: str,
    shown: str = "",
    temperature: float = 0.0,
) -> Turn:
    """Answer one question in chat mode (v0.1): one model call, plus one repair on error.

    `shown` is the worked-examples block placed before the question (see examples.py).
    Raises fireworks.FireworksError only if the API is unreachable.
    """
    start = time.perf_counter()
    messages = build_messages(briefing, history[-cfg.history_turns :], shown + question, cfg.dialect)
    usage, llm_s, sql_s, sql, error = Usage(), 0.0, 0.0, "", ""

    for attempt in range(1, cfg.max_repairs + 2):
        completion = fireworks.chat(
            messages,
            model=cfg.model,
            api_key=api_key,
            response_format=REPLY_FORMAT,
            reasoning_effort=cfg.reasoning_effort,
            temperature=temperature,
            session_id=cfg.cache_key,
        )
        usage, llm_s = usage + completion.usage, llm_s + completion.latency_s
        sql_start = time.perf_counter()
        try:
            reply = parse_reply(completion)
            if not reply.sql.strip():
                return declined_turn(question, reply, attempts=attempt, usage=usage, llm_s=llm_s, start=start)
            sql = guard_sql(reply.sql)
            columns, rows, truncated = db.query(engine, sql, timeout_s=cfg.sql_timeout_s, max_rows=cfg.max_rows)
            return Turn(
                question=question, sql=sql, columns=columns, rows=rows, truncated=truncated,
                attempts=attempt, usage=usage, llm_s=llm_s, stop_reason="rows" if rows else "answer",
                sql_s=sql_s + time.perf_counter() - sql_start,
                total_s=time.perf_counter() - start,
            )  # fmt: skip
        except (ReplyError, db.QueryError) as exc:
            sql_s += time.perf_counter() - sql_start
            error = str(exc)
            spent = budget_reason(cfg, calls=attempt, tokens=_tokens(usage), elapsed_s=time.perf_counter() - start)
            if spent:
                return Turn(
                    question=question, sql=sql, error=error, attempts=attempt, usage=usage, llm_s=llm_s,
                    sql_s=sql_s, stop_reason=spent, total_s=time.perf_counter() - start,
                )  # fmt: skip
            messages = [*messages, *repair_messages(completion.content, error)]

    return Turn(
        question=question, sql=sql, error=error, attempts=cfg.max_repairs + 1,
        usage=usage, llm_s=llm_s, sql_s=sql_s, stop_reason="error", total_s=time.perf_counter() - start,
    )  # fmt: skip


def answer_by_vote(question: str, *, cfg: Config, **kwargs) -> Turn:
    """Write cfg.drafts queries in parallel (the first at temperature 0) and return the result most of them agree on."""
    start = time.perf_counter()
    temps = [0.0] + [cfg.draft_temperature] * (cfg.drafts - 1)
    with ThreadPoolExecutor(max_workers=cfg.drafts) as pool:
        turns = list(pool.map(lambda t: answer(question, cfg=cfg, temperature=t, **kwargs), temps))
    return pick_majority(turns).model_copy(update={
        "usage": sum((t.usage for t in turns), Usage()), "attempts": sum(t.attempts for t in turns),
        "llm_s": max(t.llm_s for t in turns), "total_s": time.perf_counter() - start,
    })


def pick_majority(turns: list[Turn]) -> Turn:
    """The first turn of the largest group with the same result rows; ties go to the earliest draft."""
    ok = [t for t in turns if t.ok]
    if not ok:
        return turns[0]
    key = lambda t: frozenset(repr(r) for r in t.rows)
    votes = Counter(key(t) for t in ok)
    return max(ok, key=lambda t: (votes[key(t)], -ok.index(t)))


def declined_turn(
    question: str, reply: SQLReply, *, attempts: int, usage: Usage, llm_s: float, start: float,
    tool_calls: int = 0, trace: tuple[Step, ...] = (),
) -> Turn:
    """No query: the model judged the message not a question about the data. Nothing runs, nothing joins history."""
    reason = reply.reasoning.strip()
    return Turn(
        question=question, sql="", error=f"{NOT_A_QUESTION}: {reason}" if reason else NOT_A_QUESTION, declined=True,
        attempts=attempts, usage=usage, tool_calls=tool_calls, trace=trace, stop_reason="declined", llm_s=llm_s,
        total_s=time.perf_counter() - start,
    )  # fmt: skip


def budget_reason(cfg: Config, *, calls: int, tokens: int, elapsed_s: float) -> str | None:
    """The first per-question budget that is used up, or None. Model calls, then tokens, then wall time."""
    if calls >= cfg.max_turns:
        return "max_turns"
    if tokens >= cfg.max_tokens:
        return "max_tokens"
    if elapsed_s >= cfg.max_seconds:
        return "max_seconds"
    return None


def _tokens(usage: Usage) -> int:
    return usage.prompt_tokens + usage.completion_tokens


def build_messages(briefing: str, history: tuple[Turn, ...], question: str, dialect: str = "sqlite") -> list[Message]:
    """System briefing first (stable, cacheable prefix), then prior turns, then the question."""
    messages = [Message(role="system", content=for_dialect(SYSTEM_PROMPT, dialect) + briefing)]
    for turn in history:
        if turn.ok:
            reply = SQLReply(reasoning="", sql=turn.sql).model_dump_json()
            messages += [Message(role="user", content=turn.question), Message(role="assistant", content=reply)]
    return [*messages, Message(role="user", content=question)]


def repair_messages(bad_reply: str, error: str) -> list[Message]:
    return [
        Message(role="assistant", content=bad_reply),
        Message(role="user", content=f"That failed: {error}\nFix it and reply with the corrected query in the same JSON format."),
    ]


def parse_reply(completion: fireworks.Completion) -> SQLReply:
    if completion.finish_reason == "length":
        raise ReplyError("the model's reply was cut off before it finished")
    text = _strip_code_fences(completion.content)
    try:
        return SQLReply.model_validate_json(text)
    except ValidationError as exc:
        raise ReplyError(f"reply was not JSON with a 'sql' field: {text[:200]!r}") from exc


def guard_sql(sql: str) -> str:
    """Accept a single SELECT/WITH statement. The read-only session (db.py) is the real safeguard."""
    cleaned = _strip_code_fences(sql).strip().rstrip(";").strip()
    if not cleaned:
        raise ReplyError("the query was empty")
    code = STRING_LITERAL.sub("''", cleaned)  # words and semicolons inside quoted values don't count
    if ";" in code:
        raise ReplyError("only a single SQL statement is allowed")
    if not READ_ONLY_START.match(code) or WRITE_KEYWORDS.search(code):
        raise ReplyError("only read-only SELECT queries are allowed")
    return cleaned


def for_dialect(prompt: str, dialect: str) -> str:
    """The prompt with its SQLite-specific lines replaced for another database. SQLite prompts are unchanged."""
    if dialect == "sqlite":
        return prompt
    name, quoting, dates = DIALECTS.get(dialect) or (
        dialect,
        f'{dialect} dialect. Double-quote identifiers that are SQL keywords, e.g. the table "order".',
        f"For dates use {dialect}'s date functions or ranges such as col >= '1997-01-01'.",
    )
    prompt = re.sub(r"(?m)^- SQLite dialect\..*$", f"- {quoting}", prompt)
    prompt = re.sub(r"(?m)^- Dates are .*$", f"- {dates}", prompt)
    return prompt.replace("SQLite", name)


def _strip_code_fences(text: str) -> str:
    match = re.search(r"```(?:json|sql)?\s*(.*?)```", text, re.DOTALL)
    return (match.group(1) if match else text).strip()

# --- sessions: one interface over every version ------------------------------------------------
#
#   chat    v0.1: one model call with the full briefing, plus one repair on error
#   agent   v0.2: a Strands agent that explores the schema with tools, then answers
#   routed  v0.3: System One scores the question, then this opens chat or agent
#                 (a question scored `web` skips this and goes to web.answer)
#
# agent.py imports this module, so it is imported inside the functions (and Strands loads only in agent mode).

MODES = ("chat", "agent", "routed")

Ask = Callable[[str, tuple[Turn, ...]], Turn]


class CachedSQL(BaseModel):
    """SQL stored for a normalised question. A hit re-runs it; the rows are never stored."""

    model_config = ConfigDict(frozen=True)
    sql: str


# Process-wide, keyed by schema fingerprint so a schema change leaves every entry unread.
# The inner key includes the mode: chat and agent must not serve each other's SQL.
_ANSWERS: dict[str, tuple[tuple[str, CachedSQL], ...]] = {}
_ANSWER_LOCK = threading.Lock()


def normalise_question(question: str) -> str:
    """Case and whitespace folded, so a repeated dashboard question hits the cache."""
    return re.sub(r"\s+", " ", question.strip().casefold())


def lookup_answer(fingerprint: str, mode: str, question: str) -> CachedSQL | None:
    wanted = f"{mode}\n{normalise_question(question)}"
    with _ANSWER_LOCK:
        return next((item for key, item in _ANSWERS.get(fingerprint, ()) if key == wanted), None)


def store_answer(fingerprint: str, mode: str, question: str, sql: str) -> None:
    wanted = f"{mode}\n{normalise_question(question)}"
    with _ANSWER_LOCK:
        kept = tuple((key, item) for key, item in _ANSWERS.get(fingerprint, ()) if key != wanted)
        _ANSWERS[fingerprint] = (*kept, (wanted, CachedSQL(sql=sql)))


def drop_answer(fingerprint: str, mode: str, question: str) -> None:
    wanted = f"{mode}\n{normalise_question(question)}"
    with _ANSWER_LOCK:
        _ANSWERS[fingerprint] = tuple((key, item) for key, item in _ANSWERS.get(fingerprint, ()) if key != wanted)


def clear_answers() -> None:
    with _ANSWER_LOCK:
        _ANSWERS.clear()


def replay_answer(question: str, sql: str, engine: Engine, cfg: Config, fingerprint: str) -> Turn:
    """A cache hit: no model call, the stored SQL run again so the rows are current."""
    start = time.perf_counter()
    try:
        columns, rows, truncated = db.query(engine, sql, timeout_s=cfg.sql_timeout_s, max_rows=cfg.max_rows)
    except db.QueryError as exc:
        drop_answer(fingerprint, cfg.mode, question)
        return Turn(
            question=question, sql=sql, error=str(exc), attempts=0, stop_reason="error",
            sql_s=time.perf_counter() - start, total_s=time.perf_counter() - start,
        )  # fmt: skip
    return Turn(
        question=question, sql=sql, columns=columns, rows=rows, truncated=truncated, attempts=0,
        stop_reason="cache", sql_s=time.perf_counter() - start, total_s=time.perf_counter() - start,
    )  # fmt: skip


def make_session(cfg: Config, engine: Engine, tables: tuple[Table, ...], api_key: str) -> Ask:
    """A fresh conversation in chat or agent mode: ask(question, history) -> Turn. Call again to reset.

    Routed mode decides per question first, then calls this with chat or agent. A session built
    before that decision would ignore the route.
    """
    if cfg.mode == "routed":
        raise ValueError("routed mode decides per question, then calls make_session with chat or agent")
    if cfg.mode == "web":
        raise ValueError("web questions have no SQL session; answer them with web.answer")
    briefing = render_briefing(tables)
    fingerprint = cfg.schema_fingerprint or schema_key(engine)
    index = examples.load_index(cfg.examples_path) if cfg.examples_k else None

    def show(question: str) -> str:
        return examples.render(examples.similar(question, index, cfg.examples_k)) if index else ""

    cfg = cfg.model_copy(update={
        "dialect": db.dialect(engine),
        "cache_key": cfg.cache_key or cache_key(cfg.mode, briefing),
        "schema_fingerprint": fingerprint,
    })
    if cfg.mode == "agent":
        from src.agent import (  # Strands loads only in agent mode
            answer_with_agent,
            build_agent,
        )

        agent = build_agent(tables, engine, cfg, api_key)

        def inner(question: str, history: tuple[Turn, ...]) -> Turn:
            return answer_with_agent(
                agent, question, history=history, engine=engine, cfg=cfg, shown=show(question),
            )
    else:
        chat_answer = answer_by_vote if cfg.drafts > 1 else answer

        def inner(question: str, history: tuple[Turn, ...]) -> Turn:
            return chat_answer(
                question, history=history, engine=engine, briefing=briefing, cfg=cfg,
                api_key=api_key, shown=show(question),
            )

    def ask(question: str, history: tuple[Turn, ...]) -> Turn:
        # Follow-ups depend on earlier rows, so only a question with no history is cacheable.
        if not history:
            hit = lookup_answer(fingerprint, cfg.mode, question)
            if hit is not None:
                return replay_answer(question, hit.sql, engine, cfg, fingerprint)
        turn = inner(question, history)
        if not history and turn.ok and turn.sql:
            store_answer(fingerprint, cfg.mode, question, turn.sql)
        return turn

    return ask


def cache_key(mode: str, briefing: str) -> str:
    """Same database and mode, same key: every session shares the cached prompt prefix on one replica."""
    prefix = ""
    if mode == "agent":
        from src.agent import SYSTEM_PROMPT

        prefix = SYSTEM_PROMPT
    return hashlib.sha256(f"{mode}\n{prefix}\n{briefing}".encode()).hexdigest()[:16]
