"""Decider tests. The HTTP response is injected; nothing here calls Fireworks."""

import io
import json
import urllib.error
import urllib.request

import pytest

from src.chat import MODES, Config, Turn, make_session
from src.decider import (
    CHAT_MODEL,
    HARD_MODEL,
    RUNE_CACHED_USD_PER_MILLION,
    RUNE_INPUT_USD_PER_MILLION,
    RUNE_MODEL,
    RUNE_OUTPUT_USD_PER_MILLION,
    SYSTEMONE_URL,
    TIMEOUT_S,
    Answer,
    Request,
    Route,
    decide,
    fallback_route,
    parse_response,
    question_config,
    request_body,
    route_for,
    rune_cost,
)
from src.fireworks import FireworksError, Usage


def payload(choice="medium", confidence=0.8, input_tokens=120, cached=0, output_tokens=0, **extra):
    body = {
        "model": RUNE_MODEL,
        "answers": {
            "difficulty": {
                "type": "choice",
                "choice": choice,
                "probabilities": {"easy": 0.1, "medium": 0.8, "hard": 0.1},
                "confidence": confidence,
            }
        },
        "usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "output_tokens": output_tokens,
        },
    }
    body.update(extra)
    return body


class FakeBody:
    def __init__(self, raw: bytes):
        self.raw = raw

    def read(self, n=-1):
        if n is None or n < 0:
            data, self.raw = self.raw, b""
            return data
        data, self.raw = self.raw[:n], self.raw[n:]
        return data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_request_body_is_one_difficulty_question():
    body = request_body("How many accounts are in Prague?")
    assert isinstance(body, Request)
    dumped = body.model_dump()
    assert dumped == {
        "model": "accounts/fireworks/models/rune",
        "state": "How many accounts are in Prague?",
        "questions": {
            "difficulty": {
                "type": "choice",
                "instructions": "How hard is this question to answer with SQL on the database, or does it need the web?",
                "criteria": {
                    "easy": "one table, a filter, or a count",
                    "medium": "a join, a grouping, or a follow-up",
                    "hard": "several joins, ambiguity, or an earlier result",
                    "web": "not about the database: live or outside facts such as prices, news, or weather",
                },
            }
        },
    }


def test_route_for_maps_each_score():
    assert route_for("easy") == ("chat", CHAT_MODEL)
    assert route_for("medium") == ("agent", CHAT_MODEL)
    assert route_for("hard") == ("agent", HARD_MODEL)
    assert route_for("web") == ("web", CHAT_MODEL)
    with pytest.raises(FireworksError, match="impossible"):
        route_for("impossible")


def test_parse_response_maps_choice_confidence_and_usage():
    route = parse_response(payload(choice="hard", confidence=0.7, input_tokens=120, cached=4, output_tokens=0))
    assert route == Route(
        difficulty="hard",
        mode="agent",
        model=HARD_MODEL,
        confidence=0.7,
        usage=Usage(prompt_tokens=120, completion_tokens=0, cached_tokens=4),
    )
    assert route.usage.completion_tokens == 0


def test_parse_response_rejects_a_bad_shape():
    with pytest.raises(FireworksError, match="Unexpected response shape"):
        parse_response({"answers": {}})
    with pytest.raises(FireworksError, match="impossible"):
        parse_response(payload(choice="impossible"))


def test_answer_ignores_probabilities():
    answer = Answer.model_validate({"choice": "easy", "confidence": 0.4, "probabilities": {"easy": 1}})
    assert answer.choice == "easy" and answer.confidence == 0.4


def test_decide_posts_systemone_and_does_not_call_chat(monkeypatch):
    seen = {}

    def fake_chat(*args, **kwargs):
        raise AssertionError("chat completions must not be used for rune")

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["type"] = request.get_header("Content-type")
        seen["body"] = json.loads(request.data.decode())
        seen["timeout"] = timeout
        return FakeBody(json.dumps(payload(choice="easy", confidence=0.66, input_tokens=118)).encode())

    monkeypatch.setattr("src.fireworks.chat", fake_chat)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    route = decide("How many accounts?", "test-key")
    assert seen["url"] == SYSTEMONE_URL
    assert "chat/completions" not in seen["url"]
    assert seen["auth"] == "Bearer test-key"
    assert seen["type"] == "application/json"
    assert seen["timeout"] == TIMEOUT_S
    assert seen["body"] == request_body("How many accounts?").model_dump()
    assert route == Route(
        difficulty="easy", mode="chat", model=CHAT_MODEL, confidence=0.66,
        usage=Usage(prompt_tokens=118, completion_tokens=0, cached_tokens=0),
    )


@pytest.mark.parametrize("boom", [
    urllib.error.HTTPError(SYSTEMONE_URL, 400, "bad", {}, io.BytesIO(b"chat completions are not served")),
    urllib.error.HTTPError(SYSTEMONE_URL, 503, "down", {}, io.BytesIO(b"unavailable")),
    urllib.error.URLError("no route"),
    TimeoutError("timed out"),
])
def test_transport_errors_fall_back_to_chat(monkeypatch, boom):
    def fake_urlopen(request, timeout):
        raise boom

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert decide("How many accounts?", "k") == fallback_route()
    assert fallback_route() == Route(difficulty="easy", mode="chat", model=CHAT_MODEL, confidence=0.0, usage=Usage())


def test_bad_json_and_bad_scores_fall_back_to_chat(monkeypatch):
    answers = iter([
        FakeBody(b"{"),
        FakeBody(json.dumps({"nope": True}).encode()),
        FakeBody(json.dumps(payload(choice="impossible")).encode()),
    ])

    def fake_urlopen(request, timeout):
        return next(answers)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert decide("q", "k") == fallback_route()
    assert decide("q", "k") == fallback_route()
    assert decide("q", "k") == fallback_route()


def test_rune_price_and_a_day_of_decisions():
    assert RUNE_INPUT_USD_PER_MILLION == 0.042
    assert RUNE_CACHED_USD_PER_MILLION == 0.0084
    assert RUNE_OUTPUT_USD_PER_MILLION == 0.0
    assert rune_cost(Usage(prompt_tokens=1_000_000)) == pytest.approx(0.042)
    assert rune_cost(Usage(prompt_tokens=1_000_000, cached_tokens=1_000_000)) == pytest.approx(0.0084)
    assert rune_cost(Usage(prompt_tokens=1_000_000, completion_tokens=50)) == pytest.approx(0.042)
    day = rune_cost(Usage(prompt_tokens=120)) * 30_000
    assert day == pytest.approx(0.1512)
    assert round(day, 2) == 0.15


def test_question_config_copies_the_route_and_leaves_other_modes(monkeypatch):
    monkeypatch.setattr(
        "src.decider.decide",
        lambda question, api_key: Route(difficulty="hard", mode="agent", model=HARD_MODEL, confidence=0.9, usage=Usage(prompt_tokens=120)),
    )
    cfg = Config(mode="routed", model="accounts/fireworks/models/other")
    routed = question_config(cfg, "join the hard ones", "k")
    assert routed.mode == "agent" and routed.model == HARD_MODEL
    assert cfg.model == "accounts/fireworks/models/other"  # frozen; the original is unchanged
    plain = Config(mode="chat", model=CHAT_MODEL, history_rows=0)
    assert question_config(plain, "q", "k") is plain


def test_routed_is_a_mode_and_make_session_rejects_it():
    from src.cli import parse_args
    from src.eval.run import MODE_SETTINGS, PRICES, cost

    assert "routed" in MODES
    assert parse_args(["--routed"]).mode == "routed"
    assert parse_args([]).mode == "chat"
    with pytest.raises(SystemExit):
        parse_args(["--chat", "--routed"])
    assert MODE_SETTINGS["routed"] == {"mode": "routed"}
    with pytest.raises(ValueError, match="routed"):
        make_session(Config(mode="routed"), None, (), "k")
    turn = Turn(question="q", sql="select 1", usage=Usage(prompt_tokens=1_000_000))
    assert RUNE_MODEL in PRICES
    assert cost(turn, RUNE_MODEL) == pytest.approx(0.042)


def test_open_question_builds_a_session_only_after_the_score(monkeypatch):
    from src.cli import open_question

    ask = object()
    cfg = Config(mode="chat", model=CHAT_MODEL)
    assert open_question(cfg, "q", ask, None, (), "k") == (ask, cfg)

    def fake_decide(question, api_key):
        assert question == "several joins" and api_key == "k"
        return Route(difficulty="hard", mode="agent", model=HARD_MODEL, confidence=0.5, usage=Usage())

    seen = {}

    def fake_make_session(turn_cfg, engine, tables, api_key):
        seen["cfg"] = turn_cfg
        return "session"

    monkeypatch.setattr("src.decider.decide", fake_decide)
    monkeypatch.setattr("src.cli.make_session", fake_make_session)
    session, turn_cfg = open_question(Config(mode="routed", model=CHAT_MODEL), "several joins", None, None, (), "k")
    assert session == "session"
    assert turn_cfg.mode == "agent" and turn_cfg.model == HARD_MODEL
    assert seen["cfg"] is turn_cfg


def test_eval_routed_decides_before_each_session(monkeypatch):
    import src.eval.run as ev
    from src.eval.run import (
        Conversation,
        FollowupTurn,
        Question,
        run_conversation,
        run_one,
    )

    order = []

    def connect():
        order.append("connect")
        return object()

    def fake_decide(question, api_key):
        order.append(("decide", question))
        choice = "easy" if question == "count" else "hard"
        mode, model = route_for(choice)
        return Route(difficulty=choice, mode=mode, model=model, confidence=0.8, usage=Usage(prompt_tokens=120))

    def fake_make_session(cfg, engine, tables, api_key):
        order.append(("session", cfg.mode, cfg.model))

        def ask(question, history):
            order.append(("ask", question, len(history)))
            return Turn(question=question, sql="SELECT 1", columns=("n",), rows=((1,),))

        return ask

    monkeypatch.setattr(ev.db, "connect", connect)
    monkeypatch.setattr("src.decider.decide", fake_decide)
    monkeypatch.setattr(ev, "make_session", fake_make_session)

    question = Question(id="q1", question="count", tier=1, gold_sql="SELECT 1")
    record = run_one("routed", question, Config(mode="routed"), (), "k", [(1,)])
    assert record.correct and record.mode == "routed"
    assert order == ["connect", ("decide", "count"), ("session", "chat", CHAT_MODEL), ("ask", "count", 0)]

    order.clear()
    chat = run_one("chat", question, Config(mode="chat"), (), "k", [(1,)])
    assert chat.correct
    assert [step for step in order if step == "decide" or (isinstance(step, tuple) and step[0] == "decide")] == []
    assert ("session", "chat", CHAT_MODEL) in order

    order.clear()
    conv = Conversation(id="c", tier=2, turns=(
        FollowupTurn(question="count", gold_sql="SELECT 1"),
        FollowupTurn(question="join them", gold_sql="SELECT 1"),
    ))
    records = run_conversation("routed", conv, Config(mode="routed"), (), "k", {"c.1": [(1,)], "c.2": [(1,)]})
    assert [r.correct for r in records] == [True, True]
    assert order == [
        "connect",
        ("decide", "count"), ("session", "chat", CHAT_MODEL), ("ask", "count", 0),
        ("decide", "join them"), ("session", "agent", HARD_MODEL), ("ask", "join them", 1),
    ]

    order.clear()
    run_conversation("agent", conv, Config(mode="agent"), (), "k", {"c.1": [(1,)], "c.2": [(1,)]})
    assert order[0] == "connect" and order[1] == ("session", "agent", CHAT_MODEL)
    assert [step[0] for step in order if isinstance(step, tuple) and step[0] == "session"] == ["session"]
    assert ("ask", "join them", 1) in order


def test_web_route_opens_no_session_and_make_session_rejects_web(monkeypatch):
    from src.cli import open_question

    def fake_decide(question, api_key):
        return Route(difficulty="web", mode="web", model=CHAT_MODEL, confidence=0.9, usage=Usage())

    def no_session(*args):
        raise AssertionError("a web question must not open a SQL session")

    monkeypatch.setattr("src.decider.decide", fake_decide)
    monkeypatch.setattr("src.cli.make_session", no_session)
    session, turn_cfg = open_question(Config(mode="routed"), "nvidia stock price", None, None, (), "k")
    assert session is None and turn_cfg.mode == "web" and turn_cfg.model == CHAT_MODEL
    with pytest.raises(ValueError, match="web"):
        make_session(Config(mode="web"), None, (), "k")


def test_eval_scores_a_web_route_as_wrong_without_a_session(monkeypatch):
    import src.eval.run as ev
    from src.eval.run import (
        WEB_MISROUTE,
        Conversation,
        FollowupTurn,
        Question,
        run_conversation,
        run_one,
    )

    def fake_decide(question, api_key):
        return Route(difficulty="web", mode="web", model=CHAT_MODEL, confidence=0.6, usage=Usage())

    def no_session(*args):
        raise AssertionError("a web route must not open a SQL session")

    monkeypatch.setattr(ev.db, "connect", lambda: object())
    monkeypatch.setattr("src.decider.decide", fake_decide)
    monkeypatch.setattr(ev, "make_session", no_session)

    record = run_one("routed", Question(id="q1", question="count", tier=1, gold_sql="SELECT 1"), Config(mode="routed"), (), "k", [(1,)])
    assert not record.correct and record.error == WEB_MISROUTE and record.sql == ""

    conv = Conversation(id="c", tier=2, turns=(FollowupTurn(question="count", gold_sql="SELECT 1"),))
    records = run_conversation("routed", conv, Config(mode="routed"), (), "k", {"c.1": [(1,)]})
    assert [(r.correct, r.error) for r in records] == [(False, WEB_MISROUTE)]
