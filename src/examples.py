"""Worked examples: finds the solved questions most like a new one, so the model sees how similar questions were answered.

This module owns the example corpus and the lookup. A corpus is a JSON list in BIRD's format ({"question", "SQL",
"db_id"}), such as BIRD's training set (eval/bird/train.json, 69 databases other than the ones we test on). Similarity
is plain word overlap, weighted so rare words count more than common ones; no model call and no embeddings. The
examples teach the house style of an answer (which columns, how to count, how to compute a ratio), not table names.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "did", "do", "does", "for", "from", "had", "has", "have", "how",
    "in", "is", "it", "its", "of", "on", "or", "that", "the", "their", "them", "there", "these", "they", "this", "those",
    "to", "was", "were", "what", "when", "where", "which", "who", "whom", "whose", "why", "with",
})
HEADER = ("Worked examples: solved questions from other databases that resemble this one. Their tables are not yours: "
          "copy how they answer (which columns they return, how they count and compute), never their table or column names.")


class Example(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)
    question: str
    sql: str = Field(alias="SQL")
    db_id: str = ""


class Index(BaseModel):
    """A corpus with each question's words and each word's weight, computed once."""

    model_config = ConfigDict(frozen=True)
    examples: tuple[Example, ...]
    words: tuple[frozenset[str], ...]
    weight: dict[str, float]


def words(text: str) -> frozenset[str]:
    return frozenset(w for w in WORD.findall(text.lower()) if w not in STOPWORDS)


def build_index(examples: tuple[Example, ...]) -> Index:
    sets = tuple(words(e.question) for e in examples)
    counts = Counter(w for s in sets for w in s)
    n = len(sets)
    return Index(examples=examples, words=sets, weight={w: math.log(1 + n / c) for w, c in counts.items()})


def similar(question: str, index: Index, k: int) -> tuple[Example, ...]:
    """The k examples sharing the most rare words with the question, best first; never the question itself."""
    asked = words(question)
    scored = ((sum(index.weight[w] for w in asked & s), i) for i, s in enumerate(index.words)
              if index.examples[i].question.strip() != question.strip())
    best = sorted((pair for pair in scored if pair[0] > 0), key=lambda p: (-p[0], p[1]))[:k]
    return tuple(index.examples[i] for _, i in best)


def render(examples: tuple[Example, ...]) -> str:
    """The block shown before the question; empty when there are no examples."""
    if not examples:
        return ""
    shown = "\n\n".join(f"Q: {e.question}\nSQL: {e.sql}" for e in examples)
    return f"{HEADER}\n\n{shown}\n\nQuestion: "


@lru_cache(maxsize=4)
def load_index(path: str) -> Index:
    """The corpus at path, indexed once per process."""
    file = Path(path)
    if not file.is_file():
        raise SystemExit(f"No examples file at {file}. For BIRD's: uv run --with remotezip python -m src.eval.bird train")
    return build_index(TypeAdapter(tuple[Example, ...]).validate_json(file.read_bytes()))
