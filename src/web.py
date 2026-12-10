"""Answer questions that need the internet: a DuckDuckGo search, then one base-model call.

Routed mode sends a question here when System One scores it `web`. There is no SQL and no agent:
the search results go to the base model with the question, and it answers from them with sources.
`ddg_search` is the network edge for search; the model call goes through `fireworks.chat`.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import date

from pydantic import BaseModel, ConfigDict, ValidationError

from src import fireworks
from src.chat import Config, ReplyError
from src.fireworks import Completion, Message, Usage

MAX_RESULTS = 5
SEARCH_TIMEOUT_S = 10
SEARCH_RETRIES = 1  # engines briefly rate-limit bursts; one retry after a pause rides it out
SEARCH_RETRY_PAUSE_S = 2.0
SEARCH_BACKEND = "auto"  # DuckDuckGo plus fallback engines; DuckDuckGo alone answers automated searches with a bot check
NO_RESULTS = "The web search found nothing for this question"

SYSTEM_PROMPT = """\
You answer questions from web search results. Today is {today}.

Use only the numbered search results below. If they do not contain the answer, say so plainly \
instead of guessing. For numbers that change over time, such as prices, name the result they come \
from and its date if the result gives one. Keep the answer to two or three sentences.

Reply as JSON: {{"answer": "<the answer>", "sources": [<numbers of the results you used>]}}

# Search results
{results}"""


class WebSearchError(RuntimeError):
    """The web search failed or could not be reached."""


class SearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    title: str
    url: str
    snippet: str


class WebReply(BaseModel):
    """The model's structured reply."""

    model_config = ConfigDict(frozen=True)
    answer: str
    sources: tuple[int, ...] = ()


class WebTurn(BaseModel):
    model_config = ConfigDict(frozen=True)
    question: str
    answer: str = ""
    sources: tuple[SearchResult, ...] = ()
    error: str | None = None
    usage: Usage = Usage()
    search_s: float = 0.0
    llm_s: float = 0.0
    total_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None


REPLY_FORMAT = fireworks.json_schema_format("web_reply", WebReply.model_json_schema())

Search = Callable[[str, int], tuple[SearchResult, ...]]
Chat = Callable[..., Completion]


def answer(
    question: str,
    *,
    cfg: Config,
    api_key: str,
    search: Search | None = None,
    chat: Chat | None = None,
    today: date | None = None,
) -> WebTurn:
    """Search the web for the question, then answer from the results with one model call.

    Raises WebSearchError if the search fails and fireworks.FireworksError if the model is unreachable.
    """
    search, chat = search or ddg_search, chat or fireworks.chat
    start = time.perf_counter()
    results = search(question, MAX_RESULTS)
    search_s = time.perf_counter() - start
    if not results:
        return WebTurn(question=question, error=NO_RESULTS, search_s=search_s, total_s=time.perf_counter() - start)

    completion = chat(
        build_messages(question, results, today or date.today()),
        model=cfg.model,
        api_key=api_key,
        response_format=REPLY_FORMAT,
        reasoning_effort=cfg.reasoning_effort,
    )
    timings = {"search_s": search_s, "llm_s": completion.latency_s}
    try:
        reply = parse_reply(completion)
    except ReplyError as exc:
        return WebTurn(question=question, error=str(exc), usage=completion.usage, **timings,
                       total_s=time.perf_counter() - start)
    return WebTurn(
        question=question, answer=reply.answer, sources=cited(results, reply.sources),
        usage=completion.usage, **timings, total_s=time.perf_counter() - start,
    )  # fmt: skip


def build_messages(question: str, results: Sequence[SearchResult], today: date) -> list[Message]:
    system = SYSTEM_PROMPT.format(today=today.isoformat(), results=render_results(results))
    return [Message(role="system", content=system), Message(role="user", content=question)]


def render_results(results: Sequence[SearchResult]) -> str:
    return "\n\n".join(f"[{n}] {r.title}\n{r.url}\n{r.snippet}" for n, r in enumerate(results, 1))


def parse_reply(completion: Completion) -> WebReply:
    if completion.finish_reason == "length":
        raise ReplyError("the model's reply was cut off before it finished")
    try:
        return WebReply.model_validate_json(completion.content)
    except ValidationError as exc:
        raise ReplyError(f"reply was not JSON with an 'answer' field: {completion.content[:200]!r}") from exc


def cited(results: Sequence[SearchResult], numbers: Sequence[int]) -> tuple[SearchResult, ...]:
    """The results the model cited, in its order, without repeats. None cited: all of them."""
    picked = tuple(results[n - 1] for n in dict.fromkeys(numbers) if 1 <= n <= len(results))
    return picked or tuple(results)


def absolute_url(href: str) -> str:
    """The link if it is a real http(s) URL, otherwise empty."""
    return href if href.startswith(("http://", "https://")) else ""


def ddg_search(
    query: str, max_results: int, *, retries: int = SEARCH_RETRIES, sleep: Callable[[float], None] = time.sleep,
) -> tuple[SearchResult, ...]:
    """Web search through ddgs (DuckDuckGo plus fallback engines). The network edge of this module.

    Some engines return relative redirect links instead of URLs: their snippets are kept, the link is dropped.
    """
    from ddgs import DDGS  # loads only when a question is routed to the web
    from ddgs.exceptions import DDGSException

    for attempt in range(retries + 1):
        try:
            hits = DDGS(timeout=SEARCH_TIMEOUT_S).text(query, max_results=max_results, backend=SEARCH_BACKEND)
            break
        except DDGSException as exc:
            if attempt == retries:
                raise WebSearchError(f"Web search failed: {exc} (DuckDuckGo and the fallback engines returned nothing)") from exc
            sleep(SEARCH_RETRY_PAUSE_S * (attempt + 1))
    return tuple(
        SearchResult(title=str(h.get("title", "")), url=absolute_url(str(h.get("href", ""))), snippet=str(h.get("body", "")))
        for h in hits
    )
