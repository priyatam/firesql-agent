"""BIRD benchmark data: downloads BIRD's dev split and picks the bird-100 or bird-1000 question set from it.

This module owns the BIRD files under eval/bird/ (ignored by git): the download, the database and column-note
paths, and which questions each set holds. eval.py runs and scores them (--dataset). Unlike the model-written
golden set, BIRD's gold SQL was written by people.

  bird-100   the first 100 questions on financial, the database the CLI ships with
  bird-1000  1,000 questions sampled with a fixed seed from all 11 dev databases; each runs on its own database

Download once with: uv run python -m src.bird
"""

from __future__ import annotations

import hashlib
import random
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from src.utils import ROOT

BIRD_DIR = ROOT / "eval" / "bird"
DEV_URL = "https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip"  # the same bundle setup.sh uses
DEV_SHA256 = "cdd6d19faeb45a23970b98d3ef6c40a87987c95459c2cf12076897a60cf5a630"
INNER = "dev_20240627"  # the folder inside dev.zip
DATASETS = {"bird-100": 100, "bird-1000": 1000}
HOME_DB = "financial"  # bird-100 uses only this database
SEED = 0  # bird-1000's sample is the same on every run
TIERS = {"simple": 1, "moderate": 2, "challenging": 3}


class BirdItem(BaseModel):
    """One record of BIRD's dev.json."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)
    question_id: int
    db_id: str
    question: str
    evidence: str = ""  # BIRD's hint linking words to stored values; used only with --evidence
    sql: str = Field(alias="SQL")
    difficulty: str = "moderate"

    @property
    def tier(self) -> int:
        return TIERS.get(self.difficulty, 2)


def select(items: tuple[BirdItem, ...], name: str) -> tuple[BirdItem, ...]:
    """The questions in one dataset, in BIRD's order."""
    size = DATASETS[name]
    if name == "bird-100":
        return tuple(i for i in items if i.db_id == HOME_DB)[:size]
    picked = random.Random(SEED).sample(items, min(size, len(items)))
    return tuple(sorted(picked, key=lambda i: i.question_id))


def prompt(item: BirdItem, evidence: bool) -> str:
    """The question the model sees; BIRD's hint is appended only when asked for (real users give none)."""
    return f"{item.question}\nHint: {item.evidence}" if evidence and item.evidence.strip() else item.question


def load(name: str, bird_dir: Path = BIRD_DIR) -> tuple[BirdItem, ...]:
    path = bird_dir / "dev.json"
    if not path.is_file():
        raise SystemExit(f"No BIRD data at {bird_dir}. Download it with: uv run python -m src.bird")
    return select(TypeAdapter(tuple[BirdItem, ...]).validate_json(path.read_bytes()), name)


def db_url(db_id: str, bird_dir: Path = BIRD_DIR) -> str:
    return f"sqlite:///{bird_dir / 'dev_databases' / db_id / f'{db_id}.sqlite'}"


def docs_dir(db_id: str, bird_dir: Path = BIRD_DIR) -> Path:
    return bird_dir / "dev_databases" / db_id / "database_description"


def to_utf8(path: Path) -> None:
    """Rewrite one column-note CSV as UTF-8; a few of BIRD's are saved in a legacy encoding."""
    raw = path.read_bytes()
    try:
        raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        path.write_text(raw.decode("cp1252", errors="replace"), encoding="utf-8")


def download(bird_dir: Path = BIRD_DIR) -> None:
    """Fetch dev.zip, check its checksum, and unpack dev.json and every dev database into bird_dir."""
    bird_dir.mkdir(parents=True, exist_ok=True)
    zip_path = bird_dir / "dev.zip"
    if not zip_path.is_file():
        print(f"Downloading {DEV_URL} (about 350 MB)...")
        urllib.request.urlretrieve(DEV_URL, zip_path)
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    if digest != DEV_SHA256:
        zip_path.unlink()
        raise SystemExit(f"dev.zip checksum mismatch: expected {DEV_SHA256}, got {digest}. Run again to re-download.")
    with zipfile.ZipFile(zip_path) as bundle:
        (bird_dir / "dev.json").write_bytes(bundle.read(f"{INNER}/dev.json"))
        bundle.extract(f"{INNER}/dev_databases.zip", bird_dir)
    inner = bird_dir / INNER / "dev_databases.zip"
    with zipfile.ZipFile(inner) as databases:
        databases.extractall(bird_dir, members=[m for m in databases.namelist() if not m.startswith("__MACOSX")])
    shutil.rmtree(bird_dir / INNER)
    zip_path.unlink()
    for csv_path in (bird_dir / "dev_databases").glob("*/database_description/*.csv"):
        to_utf8(csv_path)
    print(f"BIRD dev set ready in {bird_dir.relative_to(ROOT)}")


if __name__ == "__main__":
    download(Path(sys.argv[1]) if len(sys.argv) > 1 else BIRD_DIR)
