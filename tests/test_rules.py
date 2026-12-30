"""ルールの読み取りの、例文と採点。"""

import json
import re
from collections import Counter

import pytest

from seeft_rules.baseline import main as baseline_main
from seeft_rules.reading import Reading, parse_reading
from seeft_rules.score import (
    KINDS, SETS, Example, agreement, grade, grade_all, load_examples, load_world, main, to_markdown)

WORLD = load_world()
ALL = [e for name in SETS for e in load_examples(name)]


def answer(*rules, cannot=False, ask=False):
    return {"rules": list(rules), "cannot": ["x"] * cannot, "questions": ["x"] * ask}


def staff(n, bound="min", task="T01", **kw):
    return {"type": "staff", "task_id": task, "bound": bound, "n": n, **kw}


def member(*who, bound="all", task="T06", **kw):
    return {"type": "member", "task_id": task, "who": list(who), "bound": bound, **kw}


def person(*people, bound="all", task="T06", **kw):
    return {"type": "person", "task_id": task, "people": list(people), "bound": bound, **kw}


def outcome(got, *right):
    return grade(Example("x", "", "", None, [Reading.model_validate(r) for r in right]), got, WORLD).outcome


# ---- 例文 ---------------------------------------------------------------------

def test_examples_are_well_formed():
    assert len({e.id for e in ALL}) == len(ALL) and len({e.text for e in ALL}) == len(ALL)
    tasks = {t.task_id for t in WORLD.tasks}
    people = {p.person_id for p in WORLD.people}
    for e in ALL:
        assert e.task is None or e.task in tasks, e.id
        assert set(re.findall(r"〔(.+?)〕", e.text)) <= people, e.id


def test_every_kind_of_answer_is_covered_in_both_sets():
    for name in SETS:
        first = [e.answers[0] for e in load_examples(name)]
        assert {r.type for a in first for r in a.rules} == {
            "staff", "member", "person", "meal", "break", "continuous", "stint"} - ({"stint"} if name == "dev" else set())
        assert any(a.cannot for a in first) and any(a.questions for a in first)
        assert any(a == Reading() for a in first)


def test_correct_answers_get_full_marks():
    for name in SETS:
        examples = load_examples(name)
        for i in range(max(len(e.answers) for e in examples)):  # 別の答えも、すべて正しい扱いになる
            answers = {e.id: e.answers[min(i, len(e.answers) - 1)].model_dump() for e in examples}
            assert Counter(r.outcome for r in grade_all(examples, answers, WORLD)) == {"correct": len(examples)}


# ---- 採点 ---------------------------------------------------------------------

@pytest.mark.parametrize("got, right, expected", [
    (answer(staff(4)), answer(staff(4)), "correct"),
    (answer(staff(5)), answer(staff(4)), "wrong"),
    (answer(staff(4, "max")), answer(staff(4)), "wrong"),
    (answer(staff(4), staff(9, "max")), answer(staff(4)), "wrong"),      # 余計な条件
    (answer(staff(4)), answer(staff(4), staff(9, "max")), "missed"),     # 片方を黙って読み落とした
    (answer(staff(4), ask=True), answer(staff(4), staff(9, "max")), "cautious"),
    (answer(), answer(staff(4)), "missed"),
    (answer(ask=True), answer(staff(4)), "cautious"),
    (answer(staff(4), ask=True), answer(staff(4)), "cautious"),
    (answer(), answer(ask=True), "missed"),
    (answer(cannot=True), answer(ask=True), "cautious"),                 # 人には伝わる
    (answer(staff(4), ask=True), answer(ask=True), "wrong"),             # 聞いていても、条件は作られてしまう
    (answer(staff(4)), answer(), "wrong"),
    (None, answer(), "invalid"),
    ({"rule": []}, answer(), "invalid"),
])
def test_outcome(got, right, expected):
    assert outcome(got, right) == expected


def test_best_of_the_acceptable_answers_counts():
    assert outcome(answer(ask=True), answer(staff(4)), answer(ask=True)) == "correct"


@pytest.mark.parametrize("a, b", [
    (answer(staff(4), staff(9, "max")), answer(staff(9, "max"), staff(4))),
    (answer(staff(4, start="09:00", end="17:00")), answer(staff(4))),    # T01 は 9:00〜17:00
    (answer(member("rookie", "car")), answer(member("car", "rookie"))),
    (answer(member("bureau:他局", bound="none")), answer(member("bureau:企画局"))),
    (answer(person("P01", "P02")), answer(person("P02"), person("P01"))),
])
def test_same_meaning_written_differently(a, b):
    assert outcome(a, b) == outcome(b, a) == "correct"


@pytest.mark.parametrize("a, b", [
    (answer(staff(4, start="10:00")), answer(staff(4))),
    (answer(person("P01", "P02", bound="any")), answer(person("P01", bound="any"), person("P02", bound="any"))),
    (answer(member("car", bound="min", n=1, strength="soft")), answer(member("car", bound="min", n=1))),
])
def test_different_meaning_is_not_the_same(a, b):
    assert outcome(a, b) == outcome(b, a) == "wrong"


@pytest.mark.parametrize("rule, message", [
    (staff(4, task="T99"), "T99"),
    (staff(4, start="15:00", end="09:00"), "start"),
    (staff(4, start="9:00"), "start"),
    (staff(4, start="05:00"), "05:00"),
    (member("dept:ない部門"), "ない部門"),
    (member("car", bound="min"), "n は"),
    (member("car", bound="all", n=2), "n は"),
    (person("P99"), "P99"),
    (person("P01", task=None), "task_id"),
    ({"type": "meal", "task_id": "T19", "minutes": 40}, "minutes"),
    ({"type": "uniqueness"}, "uniqueness"),
])
def test_mistakes_in_the_format_are_reported(rule, message):
    reading, errors = parse_reading(answer(rule), WORLD)
    assert reading is None and message in "".join(errors)


def test_all_mistakes_are_reported_at_once():
    assert len(parse_reading(answer(staff(4, task="T98"), person("P98", "P99")), WORLD)[1]) == 3


def test_agreement_ignores_wording():
    examples = load_examples("dev")[:2]
    runs = [{"d01": answer(staff(5)), "d02": {"questions": [q]}} for q in ("何人ですか", "人数は？")]
    assert agreement(runs, examples, WORLD) == 1
    runs[1]["d01"] = answer(staff(6))
    assert agreement(runs, examples, WORLD) == .5


# ---- 実行 ---------------------------------------------------------------------

def test_baseline_can_be_scored(tmp_path, capsys, monkeypatch):
    out = tmp_path / "a.json"
    monkeypatch.setattr("sys.argv", ["x", str(out), "--set", "dev"])
    baseline_main()
    results = grade_all(load_examples("dev"), json.loads(out.read_text(encoding="utf-8")), WORLD)
    assert not any(r.outcome == "invalid" for r in results)
    monkeypatch.setattr("sys.argv", ["x", str(out), str(out), "--set", "dev", "--show"])
    main()
    text = capsys.readouterr().out
    assert "すべての回で同じ答え: 100%" in text and all(v in text for k, v in KINDS.items() if k != "correct")


def test_unknown_id_is_rejected():
    with pytest.raises(ValueError, match="z9"):
        grade_all(load_examples("dev"), {"z9": {}}, WORLD)


def test_list_for_people_has_every_example():
    text = to_markdown(WORLD)
    assert all(f"| {e.id} |" in text for e in ALL)
    assert "上限か下限か書かれていない" in text
