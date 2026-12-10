"""Score a question with Fireworks System One, then pick chat, agent, or web.

Rune never writes SQL. Chat completions against it return 400, so `decide` posts to
/inference/v1/systemone. That is the only network call in this module.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from src.chat import Config
from src.fireworks import FireworksError, Usage

SYSTEMONE_URL = "https://api.fireworks.ai/inference/v1/systemone"
RUNE_MODEL = "accounts/fireworks/models/rune"
CHAT_MODEL = "accounts/fireworks/models/glm-5p3-flash"
HARD_MODEL = "accounts/fireworks/models/kimi-k3"
INSTRUCTIONS = "How hard is this question to answer with SQL on the database, or does it need the web?"
EASY_TEXT = "one table, a filter, or a count"
MEDIUM_TEXT = "a join, a grouping, or a follow-up"
HARD_TEXT = "several joins, ambiguity, or an earlier result"
WEB_TEXT = "not about the database: live or outside facts such as prices, news, or weather"
# Same budget as chat completions. One try: a failure falls back to chat.
TIMEOUT_S = 60.0
RUNE_INPUT_USD_PER_MILLION = 0.042
RUNE_CACHED_USD_PER_MILLION = 0.0084
RUNE_OUTPUT_USD_PER_MILLION = 0.0
ASSUMED_INPUT_TOKENS = 120
DECISIONS_PER_DAY = 30_000
PATHS = (
    ("easy", "chat", CHAT_MODEL),
    ("medium", "agent", CHAT_MODEL),
    ("hard", "agent", HARD_MODEL),
    ("web", "web", CHAT_MODEL),  # no SQL and no agent: web.answer on the base model
)


class Criteria(BaseModel):
    model_config = ConfigDict(frozen=True)
    easy: str
    medium: str
    hard: str
    web: str


class ChoiceQuestion(BaseModel):
    model_config = ConfigDict(frozen=True)
    type: Literal["choice"]
    instructions: str
    criteria: Criteria


class Questions(BaseModel):
    model_config = ConfigDict(frozen=True)
    difficulty: ChoiceQuestion


class Request(BaseModel):
    """The System One body. One question, key `difficulty`."""

    model_config = ConfigDict(frozen=True)
    model: str
    state: str
    questions: Questions


class Answer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    choice: str
    confidence: float


class Answers(BaseModel):
    model_config = ConfigDict(frozen=True)
    difficulty: Answer


class TokenUsage(BaseModel):
    model_config = ConfigDict(frozen=True)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


class Response(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    answers: Answers
    usage: TokenUsage = TokenUsage()


class Route(BaseModel):
    model_config = ConfigDict(frozen=True)
    difficulty: str
    mode: Literal["chat", "agent", "web"]
    model: str
    confidence: float
    usage: Usage


def request_body(question: str) -> Request:
    """The frozen System One request for one question."""
    return Request(
        model=RUNE_MODEL,
        state=question,
        questions=Questions(
            difficulty=ChoiceQuestion(
                type="choice",
                instructions=INSTRUCTIONS,
                criteria=Criteria(easy=EASY_TEXT, medium=MEDIUM_TEXT, hard=HARD_TEXT, web=WEB_TEXT),
            )
        ),
    )


def route_for(difficulty: str) -> tuple[Literal["chat", "agent", "web"], str]:
    """The mode and model for a score. Unknown scores raise FireworksError."""
    for name, mode, model in PATHS:
        if name == difficulty:
            return mode, model
    raise FireworksError(f"Unknown difficulty {difficulty!r}")


def parse_response(payload: Any) -> Route:
    """Read `answers.difficulty` and map System One usage onto `Usage`."""
    try:
        response = Response.model_validate(payload)
    except ValidationError as exc:
        raise FireworksError(f"Unexpected response shape: {str(payload)[:300]}") from exc
    answer = response.answers.difficulty
    mode, model = route_for(answer.choice)
    usage = Usage(
        prompt_tokens=response.usage.input_tokens,
        completion_tokens=response.usage.output_tokens,
        cached_tokens=response.usage.cached_input_tokens,
    )
    return Route(
        difficulty=answer.choice,
        mode=mode,
        model=model,
        confidence=answer.confidence,
        usage=usage,
    )


def fallback_route() -> Route:
    """Chat on glm-5p3-flash when System One fails. confidence 0 means there was no score."""
    return Route(difficulty="easy", mode="chat", model=CHAT_MODEL, confidence=0.0, usage=Usage())


def decide(question: str, api_key: str) -> Route:
    """Post one System One request and return the route. On FireworksError, use chat on glm-5p3-flash."""
    payload = json.dumps(request_body(question).model_dump()).encode()
    request = urllib.request.Request(
        SYSTEMONE_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            raise FireworksError(f"Fireworks returned HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise FireworksError(f"Could not reach Fireworks: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise FireworksError(f"System One returned invalid JSON: {exc}") from exc
        return parse_response(data)
    except FireworksError:
        return fallback_route()


def question_config(cfg: Config, question: str, api_key: str) -> Config:
    """Copy the route's mode and model onto `cfg`. Chat and agent configs are unchanged.

    A `web` route sets mode `web`: there is no SQL session, and the caller answers with web.answer.
    """
    if cfg.mode != "routed":
        return cfg
    route = decide(question, api_key)
    return cfg.model_copy(update={"mode": route.mode, "model": route.model})


def rune_cost(usage: Usage) -> float:
    """Dollars for one System One call. Output tokens are priced at 0."""
    uncached = max(usage.prompt_tokens - usage.cached_tokens, 0)
    return (
        uncached * RUNE_INPUT_USD_PER_MILLION
        + usage.cached_tokens * RUNE_CACHED_USD_PER_MILLION
        + usage.completion_tokens * RUNE_OUTPUT_USD_PER_MILLION
    ) / 1_000_000
