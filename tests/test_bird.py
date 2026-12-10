import json

import pytest

from src import db
from src.chat import Config, Turn
from src.eval import bird
from src.eval import run as ev


def item(qid: int, db_id: str, difficulty: str = "simple", evidence: str = "") -> bird.BirdItem:
    return bird.BirdItem.model_validate({"question_id": qid, "db_id": db_id, "question": f"q{qid}?", "evidence": evidence,
                                         "SQL": "SELECT 1", "difficulty": difficulty})


ITEMS = tuple(item(n, ("financial", "card_games", "superhero")[n % 3]) for n in range(1500))


def test_bird_100_is_the_first_100_financial_questions():
    picked = bird.select(ITEMS, "bird-100")
    assert len(picked) == 100 and {i.db_id for i in picked} == {"financial"}
    assert [i.question_id for i in picked] == sorted(i.question_id for i in picked)


def test_bird_1000_is_a_fixed_sample_across_databases():
    picked = bird.select(ITEMS, "bird-1000")
    assert len(picked) == 1000 and picked == bird.select(ITEMS, "bird-1000")
    assert {i.db_id for i in picked} == {"financial", "card_games", "superhero"}
    assert [i.question_id for i in picked] == sorted(i.question_id for i in picked)


def test_items_parse_birds_fields_and_map_difficulty_to_tier():
    assert item(1, "financial", "challenging").tier == 3 and item(1, "financial", "moderate").tier == 2
    assert item(1, "financial").sql == "SELECT 1"


def test_hint_is_added_only_when_asked():
    i = item(7, "financial", evidence="weekly refers to 'POPLATEK TYDNE'")
    assert bird.prompt(i, evidence=False) == "q7?"
    assert bird.prompt(i, evidence=True) == "q7?\nHint: weekly refers to 'POPLATEK TYDNE'"
    assert bird.prompt(item(8, "financial"), evidence=True) == "q8?"


def test_load_fails_loudly_without_the_download(tmp_path):
    with pytest.raises(SystemExit, match="python -m src.eval.bird"):
        bird.load("bird-100", tmp_path)


def test_load_reads_dev_json(tmp_path):
    (tmp_path / "dev.json").write_text(json.dumps([i.model_dump(by_alias=True) for i in ITEMS[:9]]))
    assert [i.question_id for i in bird.load("bird-100", tmp_path)] == [0, 3, 6]


def test_legacy_encoded_notes_become_utf8(tmp_path):
    path = tmp_path / "t.csv"
    path.write_bytes("original_column_name,column_description\nname,caf\xe9\n".encode("cp1252"))
    bird.to_utf8(path)
    assert path.read_text(encoding="utf-8").endswith("café\n")


def test_eval_accepts_dataset_flags():
    args = ev.parse_args(["--dataset", "bird-1000", "--evidence"])
    assert args.dataset == "bird-1000" and args.evidence
    assert ev.parse_args([]).dataset is None
    with pytest.raises(SystemExit):
        ev.parse_args(["--dataset", "bird-5"])


def test_run_on_answers_on_the_questions_own_database(monkeypatch):
    seen = {}

    def fake_session(cfg, engine, tables, api_key):
        seen["url"] = str(engine.url)
        return lambda question, history: Turn(question=question, sql="SELECT 1", columns=("1",), rows=((1,),))

    monkeypatch.setattr(ev, "make_session", fake_session)
    q = ev.Question(id="bird_1", question="q?", tier=1, gold_sql="SELECT 1")
    record = ev.run_on("chat", q, Config(), db.DEFAULT_URL, (), "key", [(1,)])
    assert record.correct and seen["url"].endswith("financial.sqlite")


@pytest.mark.skipif(not (bird.BIRD_DIR / "dev.json").is_file(), reason="BIRD not downloaded")
def test_downloaded_bird_100_gold_queries_run():
    items = bird.load("bird-100")
    gold, kept = ev.bird_gold(items, {"financial": bird.db_url("financial")})
    assert len(items) == 100 and len(kept) == len(items) and set(gold) == {f"bird_{i.question_id}" for i in items}


def test_dev_and_holdout_never_share_a_question():
    items = tuple(item(n, ("financial", "card_games", "superhero")[n % 3]) for n in range(3000))
    dev, holdout = bird.select(items, "bird-dev"), bird.select(items, "bird-holdout")
    assert len(dev) == 300 and {i.question_id for i in dev}.isdisjoint(i.question_id for i in holdout)
    assert set(bird.select(items, "bird-100")) <= set(dev)


def test_bird_match_compares_sets_of_rows_like_birds_own_metric():
    assert ev.bird_match([("Fast",), ("Balanced",), ("Fast",)], [("Balanced",), ("Fast",)])
    assert ev.bird_match([(1.004, "a ")], [(1.0, "a")])
    assert not ev.bird_match([("Fast",)], [("Balanced",), ("Fast",)])
