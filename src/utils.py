"""Project paths. Anchored to the repo, so the CLI and eval work from any directory."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "data" / "database_description"
