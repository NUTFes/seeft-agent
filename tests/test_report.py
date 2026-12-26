"""fidelity と report の単体テスト。実データは使わない。"""

import json

import pytest

from seeft_eval.fidelity import run_fidelity
from seeft_eval.report import evaluate, format_report, load_shift
from seeft_normalize.schema import Assignment, IntermediateSchema, Person, Task
from seeft_normalize.slots import build_slots

SLOTS = [s.slot_id for s in build_slots("1日目")]


def cells(text, person="A"):
    """1文字 = 1コマ。大文字はタスクID、「.」は空き、「b」は休憩。"""
    status = {".": "unassigned", "b": "break"}
    return [Assignment(person_id=person, slot_id=SLOTS[i], status=status.get(c, "assigned"),
                       task_id=None if c in status else c) for i, c in enumerate(text)]


def make_schema(reference="", **task):
    return IntermediateSchema(
        people=[Person(person_id="A", name="甲", bureau="総務局")],
        tasks=[Task(task_id=t, name=t, owner_bureau="総務局", **task) for t in "PQ"],
        slots=build_slots("1日目"), assignments=cells(reference))


@pytest.mark.parametrize("shift, matched, compared, coverage", [
    ("PPQQ", 4, 4, 1.0),
    ("PPPP", 2, 4, 1.0),
    ("P...", 1, 1, 0.25),    # 一致率は100%でも、比べたのは4分の1
    ("Pbbb", 1, 1, 0.25),    # 休憩は仕事のセルに数えない
    ("PPQQPP", 4, 4, 1.0),   # 参照が空のセルは比べない
])
def test_fidelity(shift, matched, compared, coverage):
    schema = make_schema("PPQQ", opt_staff=1)
    r = run_fidelity(schema, cells(shift), schema.assignments)
    assert (r.matched, r.compared, r.coverage) == (matched, compared, coverage)
    assert r.cell_match == matched / compared


def test_fidelity_without_overlap_is_none():
    schema = make_schema("PP..", opt_staff=1)
    r = run_fidelity(schema, cells("..PP"), schema.assignments)
    assert r.cell_match is None and r.coverage == 0


def test_fidelity_ignores_out_of_scope_reference_and_rejects_double_booking():
    schema = make_schema("ZP", opt_staff=1)  # Z は対象外のタスク
    r = run_fidelity(schema, cells("PP") + cells(".Q"), schema.assignments)
    assert (r.matched, r.compared, r.reference_assigned) == (0, 1, 1)


def test_report_compares_with_reference():
    schema = make_schema("PP", start_time="06:00", end_time="06:30", min_staff=1)
    r = evaluate(schema, cells("P"))
    assert r.triple == (3, r.soft.score, 1.0)
    assert r.reference_hard_counts["staff_min"] == 2  # 参照は Q の2コマだけ不足
    assert "hard違反: 3件(参照 2件、差 +1)" in format_report(r)


def test_report_without_a_reference():
    r = evaluate(make_schema(), cells("PP"))
    assert r.reference_hard_counts is None and r.fidelity.cell_match is None
    text = format_report(r)
    assert "参照シフトなし" in text and "差" not in text


def test_soft_is_parenthesized_only_when_infeasible():
    ok = make_schema("P")
    ng = make_schema("P", start_time="06:00", end_time="06:15", min_staff=1)
    assert "soft (" in format_report(evaluate(ng, cells("P"))).splitlines()[0]
    assert "soft (" not in format_report(evaluate(ok, cells("P"))).splitlines()[0]


def test_evaluate_accepts_an_iterator():
    schema = make_schema("PQ")
    assert evaluate(schema, iter(cells("PQ"))) == evaluate(schema, cells("PQ"))


def test_load_shift(tmp_path):
    rows = [a.model_dump(mode="json") for a in cells("PQ")]
    path = tmp_path / "shift.json"
    for data in (rows, {"assignments": rows}):
        path.write_text(json.dumps(data), encoding="utf-8")
        assert load_shift(path) == cells("PQ")
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="assignments"):
        load_shift(path)
