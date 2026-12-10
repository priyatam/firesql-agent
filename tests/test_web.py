"""Web answers. Search and the model are injected; nothing here reaches DuckDuckGo or Fireworks."""

from datetime import date

import pytest

from src.chat import Config
from src.fireworks import Completion, Usage
from src.web import (
    NO_RESULTS,
    REPLY_FORMAT,
    SEARCH_BACKEND,
    SearchResult,
    WebSearchError,
    answer,
    build_messages,
    cited,
    ddg_search,
)

RESULTS = (
    SearchResult(title="NVDA quote", url="https://a.example/nvda", snippet="NVIDIA (NVDA) last traded at $1.00"),
    SearchResult(title="Chip news", url="https://b.example/news", snippet="Chip stocks rose on Tuesday"),
)


def fake_search(results=RESULTS, seen=None):
    def search(query, max_results):
        if seen is not None:
            seen.append((query, max_results))
        return results
    return search


def fake_chat(content, seen=None, finish_reason="stop"):
    def chat(messages, **kwargs):
        if seen is not None:
            seen.append((messages, kwargs))
        return Completion(content=content, finish_reason=finish_reason, usage=Usage(prompt_tokens=500, completion_tokens=30), latency_s=0.4)
    return chat


def test_answer_searches_then_makes_one_base_model_call_with_the_results():
    searched, calls = [], []
    cfg = Config(model="accounts/fireworks/models/glm-5p3-flash")
    turn = answer("What is NVIDIA's stock price?", cfg=cfg, api_key="k", today=date(2026, 12, 10),
                  search=fake_search(seen=searched), chat=fake_chat('{"answer": "$1.00, per result 1.", "sources": [1]}', calls))
    assert turn.ok and turn.answer == "$1.00, per result 1." and turn.sources == RESULTS[:1]
    assert turn.usage.prompt_tokens == 500 and turn.llm_s == 0.4 and turn.total_s >= turn.search_s
    assert searched == [("What is NVIDIA's stock price?", 5)]
    assert len(calls) == 1
    messages, kwargs = calls[0]
    assert kwargs["model"] == cfg.model and kwargs["response_format"] == REPLY_FORMAT
    system = messages[0].content
    assert "Today is 2026-12-10" in system and "[1] NVDA quote" in system and "[2] Chip news" in system
    assert messages[1].role == "user" and messages[1].content == "What is NVIDIA's stock price?"


def test_no_results_skips_the_model():
    def no_chat(*args, **kwargs):
        raise AssertionError("no results means no model call")
    turn = answer("q", cfg=Config(), api_key="k", search=fake_search(results=()), chat=no_chat)
    assert turn.error == NO_RESULTS and turn.usage == Usage()


@pytest.mark.parametrize("content,finish,message", [
    ("not json", "stop", "not JSON"),
    ('{"answer": "cut', "length", "cut off"),
])
def test_unusable_replies_become_an_error_turn(content, finish, message):
    turn = answer("q", cfg=Config(), api_key="k", search=fake_search(), chat=fake_chat(content, finish_reason=finish))
    assert not turn.ok and message in turn.error and turn.usage.prompt_tokens == 500


def test_cited_keeps_order_drops_repeats_and_bad_numbers_and_falls_back_to_all():
    assert cited(RESULTS, [2, 1, 2, 9, 0]) == (RESULTS[1], RESULTS[0])
    assert cited(RESULTS, []) == RESULTS
    assert cited(RESULTS, [7]) == RESULTS


def test_build_messages_numbers_every_result():
    system = build_messages("q", RESULTS, date(2026, 1, 2))[0].content
    assert "Today is 2026-01-02" in system and "https://b.example/news" in system and "{" in system


def test_ddg_search_uses_auto_and_drops_relative_links(monkeypatch):
    import ddgs

    seen = {}

    class FakeDDGS:
        def __init__(self, timeout):
            seen["timeout"] = timeout

        def text(self, query, max_results, backend):
            seen.update(query=query, max_results=max_results, backend=backend)
            return [{"title": "T", "href": "https://x.example", "body": "B"}, {"title": "R", "href": "/go/v1/abc", "body": "S"}]

    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    assert ddg_search("nvidia", 3) == (SearchResult(title="T", url="https://x.example", snippet="B"),
                                       SearchResult(title="R", url="", snippet="S"))
    assert seen["backend"] == SEARCH_BACKEND == "auto" and seen["max_results"] == 3


def test_ddg_search_errors_fail_loudly(monkeypatch):
    import ddgs
    from ddgs.exceptions import DDGSException

    class FailingDDGS:
        def __init__(self, timeout):
            pass

        def text(self, query, max_results, backend):
            raise DDGSException("No results found.")

    monkeypatch.setattr(ddgs, "DDGS", FailingDDGS)
    pauses = []
    with pytest.raises(WebSearchError, match="Web search failed: No results found"):
        ddg_search("zzz", 5, sleep=pauses.append)
    assert pauses == [2.0]  # one retry after a pause, then fail loudly


def test_ddg_search_retry_recovers_from_a_brief_block(monkeypatch):
    import ddgs
    from ddgs.exceptions import DDGSException

    calls = []

    class FlakyDDGS:
        def __init__(self, timeout):
            pass

        def text(self, query, max_results, backend):
            calls.append(query)
            if len(calls) == 1:
                raise DDGSException("No results found.")
            return [{"title": "T", "href": "https://x.example", "body": "B"}]

    monkeypatch.setattr(ddgs, "DDGS", FlakyDDGS)
    assert len(ddg_search("nvidia", 5, sleep=lambda s: None)) == 1 and len(calls) == 2
