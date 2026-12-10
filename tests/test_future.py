"""Items 1, 5 and 7: new agent tools, the answer cache, and per-question budgets and traces."""

import time
from types import SimpleNamespace

from src import db
from src.agent import (
    BAG,
    Example,
    after_tool,
    after_tools,
    before_model,
    before_tool,
    build_agent,
    closest_examples,
    new_bag,
    read_plan,
    result_text,
    stop_for,
)
from src.chat import Config, SQLReply, Step, Turn
from src.context import Column, Table, find_columns, match_value
from src.fireworks import Completion, Usage


def _column(**update) -> Column:
    base = {
        "name": "frequency", "type": "TEXT", "is_pk": False, "label": "frequency",
        "description": "", "notes": "", "values": (),
    }
    return Column(**(base | update))


def test_find_columns_searches_names_notes_and_values():
    table = Table(
        name="account",
        row_count=3,
        columns=(_column(notes='"POPLATEK TYDNE" stands for weekly issuance', values=("POPLATEK TYDNE",)),),
    )
    hits = find_columns((table,), "weekly")
    assert [hit.column for hit in hits] == ["frequency"] and hits[0].where == "notes"
    named = find_columns((table,), "frequency")
    assert named[0].where == "name"
    coded = Table(name="district", row_count=1, columns=(_column(name="A2", label="district_name", values=("Hl.m. Praha",)),))
    assert find_columns((coded,), "Praha")[0].where == "values"
    assert find_columns((table,), "") == ()


def test_match_value_maps_a_word_through_notes_and_fuzzy_names():
    frequency = Table(
        name="account",
        row_count=1,
        columns=(_column(
            notes='"POPLATEK MESICNE" stands for monthly issuance; "POPLATEK TYDNE" stands for weekly issuance',
            values=("POPLATEK MESICNE", "POPLATEK TYDNE", "POPLATEK PO OBRATU"),
        ),),
    )
    weekly = match_value((frequency,), "frequency", "weekly")
    assert weekly[0].value == "POPLATEK TYDNE" and weekly[0].score == 1

    district = Table(
        name="district",
        row_count=3,
        columns=(_column(name="A2", label="district_name", values=("Hl.m. Praha", "Praha - vychod", "Pardubice", "Brno - mesto")),),
    )
    prague = match_value((district,), "A2", "Prague")
    assert prague[0].value == "Hl.m. Praha"
    assert "Pardubice" not in {item.value for item in prague}

    status = Table(
        name="loan",
        row_count=1,
        columns=(_column(
            name="status",
            notes="'A' stands for contract finished, no problems; 'B' stands for contract finished, loan not paid; 'C' stands for running contract, OK so far",
            values=("A", "B", "C"),
        ),),
    )
    assert [item.value for item in match_value((status,), "loan.status", "finished")] == ["A", "B"]


def test_explain_flags_full_scans_and_huge_estimates_and_runs_on_sqlite():
    scan = read_plan("sqlite", ("detail",), (("SCAN loan",),))
    assert scan.full_scan and not scan.huge
    assert not read_plan("sqlite", ("detail",), (("SEARCH account USING INDEX idx_account",),)).full_scan
    wide = read_plan("postgresql", ("QUERY PLAN",), (("Seq Scan on trans  (cost=0.00..1.00 rows=200000 width=4)",),))
    assert wide.full_scan and wide.huge and wide.row_estimate == 200_000
    assert not read_plan("postgresql", ("QUERY PLAN",), (("Index Scan using idx on account  (rows=12)",),)).full_scan
    mysql = read_plan("mysql", ("type", "rows"), (("ALL", 150_000), ("ref", 3)))
    assert mysql.full_scan and mysql.huge and mysql.row_estimate == 150_000

    engine = db.connect()
    columns, rows = db.explain(engine, "SELECT * FROM loan", timeout_s=5)
    assert rows and read_plan(db.dialect(engine), columns, rows).full_scan


def test_similar_examples_returns_the_three_closest():
    examples = (
        Example(question="How many loans are finished?", sql="SELECT 1"),
        Example(question="Average salary by region", sql="SELECT 2"),
        Example(question="How many loans are running?", sql="SELECT 3"),
        Example(question="How many loans had no problems?", sql="SELECT 4"),
        Example(question="How many loans were refused?", sql="SELECT 5"),
    )
    found = closest_examples("How many loans are finished with no problems?", examples)
    assert len(found) == 3 and found[0].sql == "SELECT 1" and "SELECT 2" not in {item.sql for item in found}
    assert closest_examples("zzzz", examples) == ()
    assert closest_examples("anything", ()) == ()


def test_prompt_and_tools_cover_the_new_surface(schema=None):
    from src import agent as agent_module
    from src.context import inspect_database, load_docs

    engine = db.connect()
    tables = inspect_database(engine, load_docs())
    examples = (
        Example(question="How many loans are finished?", sql="SELECT status FROM loan"),
        Example(question="Average salary by region", sql="SELECT 2"),
    )
    built = build_agent(tables, engine, Config(mode="agent"), "test-key", examples=examples)
    for name in ("find_columns", "match_value", "explain_sql", "similar_examples", "ask_user"):
        assert name in built.tool_names
    prompt = agent_module.SYSTEM_PROMPT
    assert "no tool call" in prompt
    for name in ("find_columns", "match_value", "explain_sql", "similar_examples", "ask_user"):
        assert name in prompt

    found = result_text(built.tool.find_columns(terms="weekly"))
    assert "frequency" in found and "POPLATEK TYDNE" in found
    prague = result_text(built.tool.match_value(column="A2", text="Prague"))
    assert "Hl.m. Praha" in prague
    plan = result_text(built.tool.explain_sql(sql="SELECT * FROM loan"))
    assert "full scan" in plan
    similar = result_text(built.tool.similar_examples(question="How many loans are finished?"))
    assert "SELECT status FROM loan" in similar
    asked = result_text(built.tool.ask_user(question="Which region?"))
    assert "Which region?" in asked


def test_hooks_stop_on_time_repeats_rows_and_a_question():
    late = new_bag(time.perf_counter() - 5, 1.0)
    model = SimpleNamespace(invocation_state={BAG: late}, cancel=False)
    before_model(model)
    assert model.cancel and late["stop"] == ["max_seconds"]

    bag = new_bag(time.perf_counter(), 30.0)
    state = {BAG: bag}
    use = {"name": "run_sql", "input": {"sql": "SELECT 1"}}
    event = SimpleNamespace(invocation_state=state, tool_use=use, cancel_tool=False)
    before_tool(event)
    before_tool(event)
    assert event.cancel_tool and bag["stop"] == ["repeated_tool"]
    assert bag["seen"] == ["run_sql sql=SELECT 1"]

    fresh = new_bag(time.perf_counter(), 30.0)
    state = {BAG: fresh}
    after_tool(SimpleNamespace(
        invocation_state=state,
        tool_use={"name": "run_sql", "input": {"sql": "SELECT 1"}},
        result={"content": [{"text": "n\n1\n(1 rows)"}]},
        duration=0.004,
    ))
    done = SimpleNamespace(invocation_state=state, end_turn=False)
    after_tools(done)
    assert done.end_turn and fresh["tested_sql"] == ["SELECT 1"] and fresh["stop"] == ["rows"]
    step = fresh["steps"][0]
    assert step == Step(tool="run_sql", arguments=(("sql", "SELECT 1"),), rows=1, milliseconds=4.0)

    asking = new_bag(time.perf_counter(), 30.0)
    after_tool(SimpleNamespace(
        invocation_state={BAG: asking},
        tool_use={"name": "ask_user", "input": {"question": "Which region?"}},
        result={"content": [{"text": "Asking the user: Which region?\n(0 rows)"}]},
        duration=0.0,
    ))
    assert asking["stop"] == ["ask_user"] and asking["ask"] == ["Which region?"]
    # a question to the user wins over rows already recorded
    asking["stop"][:] = ["rows"]
    asking["tested_sql"].append("SELECT 1")
    after_tool(SimpleNamespace(
        invocation_state={BAG: asking},
        tool_use={"name": "ask_user", "input": {"question": "Which year?"}},
        result={"content": [{"text": "(0 rows)"}]},
        duration=0.0,
    ))
    assert asking["stop"] == ["ask_user"]


def test_stop_for_names_the_budget_before_a_finished_query():
    assert stop_for(hook="", strands="limit_turns", elapsed_s=0.1, max_seconds=120, declined=False, failed=True, have_sql=False, have_rows=False) == "max_turns"
    assert stop_for(hook="", strands="limit_total_tokens", elapsed_s=0.1, max_seconds=120, declined=False, failed=True, have_sql=False, have_rows=False) == "max_tokens"
    assert stop_for(hook="", strands="cancelled", elapsed_s=0.0, max_seconds=0, declined=False, failed=True, have_sql=False, have_rows=False) == "max_seconds"
    assert stop_for(hook="repeated_tool", strands=None, elapsed_s=0.1, max_seconds=120, declined=False, failed=False, have_sql=False, have_rows=False) == "repeated_tool"
    assert stop_for(hook="ask_user", strands=None, elapsed_s=0.1, max_seconds=120, declined=False, failed=False, have_sql=True, have_rows=True) == "ask_user"
    assert stop_for(hook="rows", strands="end_turn", elapsed_s=0.2, max_seconds=120, declined=False, failed=False, have_sql=True, have_rows=False) == "rows"
    assert stop_for(hook="", strands=None, elapsed_s=0.1, max_seconds=120, declined=True, failed=False, have_sql=False, have_rows=False) == "declined"


def test_agent_turn_records_the_stop_reason(schema=None):
    from src.agent import answer_with_agent

    engine = db.connect()
    from src.context import inspect_database, load_docs

    tables = inspect_database(engine, load_docs())
    built = build_agent(tables, engine, Config(mode="agent"), "test-key")
    ok = answer_with_agent(built, "How many loans?", engine=engine, cfg=Config(), call=lambda a, q: SimpleNamespace(structured_output=SQLReply(reasoning="", sql="SELECT COUNT(*) FROM loan")))
    assert ok.ok and ok.rows == ((682,),) and ok.stop_reason == "rows" and ok.trace == ()

    limited = answer_with_agent(
        built, "q", engine=engine, cfg=Config(),
        call=lambda a, q: SimpleNamespace(structured_output=None, stop_reason="limit_turns"),
    )
    assert limited.stop_reason == "max_turns" and not limited.ok and limited.sql == ""

    timed = answer_with_agent(
        built, "q", engine=engine, cfg=Config(max_seconds=0),
        call=lambda a, q: SimpleNamespace(structured_output=None, stop_reason="cancelled"),
    )
    assert timed.stop_reason == "max_seconds" and not timed.ok

    declined = answer_with_agent(
        built, "hello", engine=engine, cfg=Config(),
        call=lambda a, q: SimpleNamespace(structured_output=SQLReply(reasoning="Not a question.", sql="")),
    )
    assert declined.declined and declined.stop_reason == "declined"


def test_answer_cache_skips_the_model_until_the_schema_or_mode_changes(monkeypatch):
    from src import chat, fireworks
    from src.context import inspect_database, load_docs

    engine = db.connect()
    tables = inspect_database(engine, load_docs())
    chat.clear_answers()
    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(messages)
        return Completion(
            content='{"reasoning": "", "sql": "SELECT COUNT(*) FROM loan"}',
            finish_reason="stop", usage=Usage(prompt_tokens=10, completion_tokens=4), latency_s=0.2,
        )

    monkeypatch.setattr(fireworks, "chat", fake_chat)
    cfg = chat.Config(mode="chat", schema_fingerprint="fp-a")
    ask = chat.make_session(cfg, engine, tables, "k")
    first = ask("How many loans?", ())
    second = ask("  HOW   many loans? ", ())
    assert first.stop_reason == "rows" and first.rows == ((682,),) and first.usage.prompt_tokens == 10
    assert second.stop_reason == "cache" and second.rows == first.rows and second.usage == Usage() and second.llm_s == 0
    assert len(calls) == 1
    ask("How many loans?", (first,))  # a follow-up is not the cached question
    assert len(calls) == 2
    assert chat.lookup_answer("fp-a", "agent", "How many loans?") is None
    assert chat.lookup_answer("fp-other", "chat", "How many loans?") is None
    chat.clear_answers()


def test_chat_does_not_repair_after_the_token_budget(monkeypatch):
    from src import chat, fireworks

    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(1)
        return Completion(
            content='{"reasoning": "", "sql": "DELETE FROM loan"}',
            finish_reason="stop", usage=Usage(prompt_tokens=80, completion_tokens=20), latency_s=0,
        )

    monkeypatch.setattr(fireworks, "chat", fake_chat)
    turn = chat.answer("q", history=(), engine=None, briefing="b", cfg=chat.Config(max_tokens=100), api_key="k")
    assert len(calls) == 1 and turn.stop_reason == "max_tokens" and not turn.ok


def test_eval_report_keeps_the_stop_reason_and_the_trace():
    from src.eval.run import summarize, to_record

    step = Step(tool="run_sql", arguments=(("sql", "SELECT 1"),), rows=1, milliseconds=4.5)
    turn = Turn(question="q", sql="SELECT 1", columns=("n",), rows=((1,),), stop_reason="rows", trace=(step,))
    record = to_record("agent", "q1", 1, 0, turn, "SELECT 1", [(1,)], "m")
    assert record.stop_reason == "rows" and record.trace[0].milliseconds == 4.5 and record.correct
    other = record.model_copy(update={"id": "q2", "stop_reason": "max_turns", "correct": False, "error": "Stopped"})
    summary = summarize([record, other], "m")
    assert summary.stops == {"rows": 1, "max_turns": 1}


def test_cli_shows_a_clarifying_question_and_the_stop_reason():
    from rich.console import Console

    from src.cli import render_turn

    console = Console(record=True, width=120, color_system=None)
    turn = Turn(question="q", sql="", clarification="Which region do you mean?", stop_reason="ask_user", total_s=0.4)
    console.print(render_turn(turn, "a/b/glm"))
    out = console.export_text()
    assert "Which region do you mean?" in out and "ask_user" in out and "SQL" not in out
    assert not turn.ok
