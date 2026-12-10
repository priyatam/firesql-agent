from src import examples
from src.chat import Turn, pick_majority

CORPUS = (
    examples.Example(question="Which school has the highest number of test takers?", sql="SELECT 1"),
    examples.Example(question="How many players are left-footed?", sql="SELECT 2"),
    examples.Example(question="List the names of drivers born in 1980.", sql="SELECT 3"),
)


def test_similar_ranks_by_shared_rare_words_and_skips_unrelated():
    index = examples.build_index(CORPUS)
    found = examples.similar("Which school in Alameda has the most test takers?", index, 2)
    assert found[0] == CORPUS[0]
    assert examples.similar("weather tomorrow", index, 2) == ()


def test_render_shows_examples_before_the_question_or_nothing():
    block = examples.render(CORPUS[:1])
    assert "not yours" in block and "Q: Which school" in block and block.endswith("Question: ")
    assert examples.render(()) == ""


def test_examples_parse_birds_format():
    e = examples.Example.model_validate({"question": "q?", "SQL": "SELECT 1", "db_id": "x", "evidence": "ignored"})
    assert e.sql == "SELECT 1" and e.db_id == "x"


def test_majority_vote_picks_the_most_common_result_and_breaks_ties_early():
    a = Turn(question="q", sql="A", rows=((1,),))
    b = Turn(question="q", sql="B", rows=((2,),))
    failed = Turn(question="q", sql="C", error="boom")
    assert pick_majority([a, b, b, failed]).sql == "B"
    assert pick_majority([a, b]).sql == "A"
    assert pick_majority([failed]).sql == "C"


def test_a_question_is_never_its_own_example():
    index = examples.build_index(CORPUS)
    assert CORPUS[1] not in examples.similar("How many players are left-footed?", index, 3)
