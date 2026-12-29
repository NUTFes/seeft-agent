"""hard_checks の単体テスト。実データは使わない。"""

import pytest

from seeft_eval.hard_checks import build_hard_constraints, run_hard_checks
from seeft_normalize.schema import (
    Assignment, Availability, Constraint, IntermediateSchema, Person, Task)
from seeft_normalize.slots import build_slots

S = [s.slot_id for s in build_slots("1日目")]


def make_schema(*tasks, unavailable=()):
    return IntermediateSchema(
        people=[Person(person_id="A", name="甲", bureau="総務局"),
                Person(person_id="B", name="乙", bureau="総務局"),
                Person(person_id="X", name="丙", bureau="企画局")],
        tasks=list(tasks), slots=build_slots("1日目"),
        availability=[Availability(person_id=p, slot_id=s, available=False, reason="授業")
                      for p, s in unavailable])


def task(task_id="T1", **kw):
    """既定は 6:00–6:30(2コマ)、人数とレベルの制約なし。"""
    return Task(**{"task_id": task_id, "name": f"作業{task_id}", "owner_bureau": "総務局",
                   "start_time": "06:00", "end_time": "06:30", **kw})


def put(person, slot, task_id="T1", status="assigned"):
    return Assignment(person_id=person, slot_id=S[slot], task_id=task_id, status=status)


def found(schema, *assignments, **kw):
    return [(v.type, v.slot_id, v.cells)
            for v in run_hard_checks(schema, assignments, **kw).violations]


def test_uniqueness():
    schema = make_schema(task("T1"), task("T2"))
    assert found(schema, put("A", 0, "T1"), put("A", 0, "T2"), put("B", 0, "T1")) \
        == [("uniqueness", S[0], [("A", S[0])])]


def test_availability_counts_only_assigned():
    schema = make_schema(task(), unavailable=[("A", S[0]), ("B", S[0])])
    assert found(schema, put("A", 0), put("B", 0, None, "break"), put("A", 1)) \
        == [("availability", S[0], [("A", S[0])])]


def test_staff_min_covers_empty_slots_and_excludes_end_time():
    schema = make_schema(task(min_staff=2))
    assert found(schema, put("A", 0), put("B", 0)) == [("staff_min", S[1], [])]


def test_staff_max():
    schema = make_schema(task(max_staff=1))
    assert found(schema, put("A", 0), put("B", 0), put("A", 1)) \
        == [("staff_max", S[0], [("A", S[0]), ("B", S[0])])]


def test_window_can_end_at_midnight():
    schema = make_schema(task(start_time="23:30", end_time="24:00", min_staff=1))
    assert [s for _, s, _ in found(schema)] == S[-2:]


def test_same_person_twice_is_one_head():
    schema = make_schema(task(min_staff=2, end_time="06:15"))
    assert [t for t, _, _ in found(schema, put("A", 0), put("A", 0))] == ["staff_min"]


def test_level3_flags_each_outsider():
    schema = make_schema(task(level=3))
    assert found(schema, put("A", 0), put("X", 0)) == [("level_fit", S[0], [("X", S[0])])]


def test_level2_needs_one_owner():
    schema = make_schema(task(level=2))
    assert found(schema, put("A", 0), put("X", 0), put("X", 1)) \
        == [("level_fit", S[1], [("X", S[1])])]


@pytest.mark.parametrize("kw", [{"level": 1}, {"level": None},
                                {"level": 3, "is_cross_bureau": True}])
def test_level_is_not_checked(kw):
    assert found(make_schema(task(**kw)), put("X", 0)) == []


def test_status_word_task_has_no_constraints():
    schema = make_schema(task(name="院講待機", min_staff=6, max_staff=15, level=3))
    assert [c.constraint_id for c in build_hard_constraints(schema)] == ["H1", "H2"]


def test_assignments_outside_hx_are_reported_but_not_violations():
    r = run_hard_checks(make_schema(task(max_staff=0)), [put("A", 5), put("A", 0, "T999")])
    assert r.feasible
    assert (r.assigned_outside_window, r.assigned_out_of_scope) == (1, 1)


def test_keyman_and_warp_are_reported_as_not_evaluated():
    r = run_hard_checks(make_schema(), [])
    assert set(r.not_evaluated) == {"keyman", "warp"}
    assert not set(r.not_evaluated) & set(r.counts)


@pytest.mark.parametrize("bad, message", [
    (Assignment(person_id="Z", slot_id=S[0], task_id="T1", status="assigned"), "person_id"),
    (Assignment(person_id="A", slot_id="2日目_00", task_id="T1", status="assigned"), "slot_id"),
    (Assignment(person_id="A", slot_id=S[0], task_id=None, status="assigned"), "task_id"),
])
def test_malformed_assignment_is_rejected(bad, message):
    with pytest.raises(ValueError, match=message):
        run_hard_checks(make_schema(task()), [bad])


def test_hard_constraint_without_checker_is_rejected():
    c = Constraint(constraint_id="C1", type="ng_pair", hardness="hard")
    with pytest.raises(ValueError, match="ng_pair"):
        run_hard_checks(make_schema(), [], [c])


def test_message_keeps_the_original_rule():
    c = Constraint(constraint_id="C1", type="staff_min", hardness="hard",
                   params={"task_id": "T1", "n": 1}, raw_text="受付は必ず1人置く")
    v = run_hard_checks(make_schema(task()), [], [c]).violations[0]
    assert v.constraint_id == "C1" and "受付は必ず1人置く" in v.message


MEAL = dict(name="昼食", start_time="06:30", end_time="07:30", min_staff=1, max_staff=1)


def test_meal_is_needed_by_people_working_around_it():
    schema = make_schema(task("T1", end_time="24:00"), task("M", **MEAL))
    a = [put("A", 0), put("A", 8)]                              # 前後に働いているのに食事がない
    b = [put("B", 0), put("B", 3, "M"), put("B", 4, "M"), put("B", 8)]
    x = [put("X", 0)]                                           # 食事の前に帰る
    (kind, _, cells), = found(schema, *a, *b, *x)
    assert kind == "meal" and {p for p, _ in cells} == {"A"}


def test_meal_headcount_is_not_checked():
    """人数の欄は「1」などの仮の値なので、何人で食べても違反にしない。"""
    schema = make_schema(task("T1", end_time="24:00"), task("M", **MEAL))
    shift = [put(p, i, t) for p in "ABX" for i, t in ((0, "T1"), (2, "M"), (3, "M"), (6, "T1"))]
    assert found(schema, *shift) == []


def test_meal_exemptions():
    away = [("A", s) for s in S[3:6]]                           # 続けて2コマ出られない
    schema = make_schema(task("T1", end_time="24:00"), task("M", **MEAL), unavailable=away)
    assert found(schema, put("A", 0), put("A", 8)) == []
    dropped = make_schema(task("T1", end_time="24:00"), task("M", **{**MEAL, "min_staff": 0, "max_staff": 0}))
    assert found(dropped, put("A", 0), put("A", 8)) == []       # 「やらない」と答えた食事
    short = make_schema(task("T1", end_time="24:00"), task("M", **MEAL))
    assert [k for k, *_ in found(short, put("A", 0), put("A", 3, "M"), put("A", 8))] == ["meal"]
