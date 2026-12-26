"""方式B: 宣言の検証と、コンパイラのテスト。"""

from collections import Counter

import pytest

from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.report import evaluate
from seeft_method_b.compiler import ALWAYS_ON, COMPILERS
from seeft_method_b.declarations import PARAMS, DeclarationError, parse_declarations
from seeft_method_b.run import default_declarations, generate_shift
from seeft_normalize.schema import Availability, IntermediateSchema, Person, Task
from seeft_normalize.slots import build_slots
from seeft_synth.generate import generate

SLOTS = [s.slot_id for s in build_slots("1日目")]


def make_schema(*tasks, away=()):
    """総務局2名(A・B)と企画局1名(X)。タスクは既定で 6:00–6:15 の1コマ。"""
    return IntermediateSchema(
        people=[Person(person_id=p, name=p, bureau=b)
                for p, b in (("A", "総務局"), ("B", "総務局"), ("X", "企画局"))],
        tasks=[Task(**{"name": t["task_id"], "owner_bureau": "総務局", "level": 1,
                       "start_time": "06:00", "end_time": "06:15", **t}) for t in tasks],
        slots=build_slots("1日目"),
        availability=[Availability(person_id=p, slot_id=SLOTS[0], available=False) for p in away])


def solve(schema, declarations=None):
    shift, plan = generate_shift(schema, declarations, time_limit=5)
    placed = {a.person_id: a.task_id for a in shift if a.status == "assigned"}
    return placed, plan, run_hard_checks(schema, shift)


def test_every_declared_type_has_a_compiler():
    assert PARAMS.keys() == COMPILERS.keys() | ALWAYS_ON


def test_reaches_target_headcount():
    placed, plan, hard = solve(make_schema(dict(task_id="T", min_staff=1, opt_staff=2)))
    assert len(placed) == 2 and hard.feasible and plan.soft_optimal


def test_one_person_cannot_cover_two_tasks():
    tasks = [dict(task_id=t, min_staff=2) for t in "TU"]
    placed, plan, hard = solve(make_schema(*tasks))
    assert plan.shortages == plan.shortage_bound == hard.total == 1
    assert len(placed) <= 3


def test_absence_is_respected_even_if_not_declared():
    schema = make_schema(dict(task_id="T", opt_staff=3), away="A")
    declared = [d for d in default_declarations(schema) if d.type != "availability"]
    placed, _, hard = solve(schema, declared)
    assert set(placed) == {"B", "X"} and hard.feasible


def test_level3_uses_only_the_owner_bureau():
    placed, plan, hard = solve(make_schema(dict(task_id="T", level=3, min_staff=3)))
    assert "X" not in placed
    assert plan.shortages == 1 and hard.counts["level_fit"] == 0


def test_level2_needs_the_owner_bureau():
    task = dict(task_id="T", level=2, opt_staff=3)
    assert len(solve(make_schema(task))[0]) == 3
    assert solve(make_schema(task, away="AB"))[0] == {}


def test_staff_max_limits_headcount():
    placed, _, hard = solve(make_schema(dict(task_id="T", opt_staff=3, max_staff=1)))
    assert len(placed) == 1 and hard.feasible


def test_task_without_target_is_not_overstaffed():
    assert len(solve(make_schema(dict(task_id="T", min_staff=1)))[0]) == 1
    assert solve(make_schema(dict(task_id="T")))[0] == {}


def test_status_word_is_not_assigned():
    assert solve(make_schema(dict(task_id="T", name="院講待機", opt_staff=2)))[0] == {}


def test_declarations_report_all_errors_at_once():
    schema = make_schema(dict(task_id="T"))
    bad = [
        {"constraint_id": "1", "type": "staff_min", "hardness": "hard",
         "params": {"task_id": "T999", "n": 1}},
        {"constraint_id": "1", "type": "staff_max", "hardness": "hard",
         "params": {"task_id": "T", "n": -1}},
        {"constraint_id": "3", "type": "warp", "hardness": "soft"},
        {"constraint_id": "4", "type": "staff_opt", "hardness": "hard",
         "params": {"task_id": "T", "n": 1}},
        {"constraint_id": "5", "type": "level_fit", "hardness": "hard",
         "params": {"task_id": "T", "level": 3, "owner_bureau": "架空局"}},
        {"type": "uniqueness"},
    ]
    with pytest.raises(DeclarationError) as e:
        parse_declarations(bad, schema)
    text = "\n".join(e.value.errors)
    for word in ("T999", "重複", "): n - ", "warp",
                 "soft で宣言", "架空局", "6件目"):
        assert word in text


def test_result_is_reproducible_and_ignores_the_reference():
    schema = generate(0)
    assert schema.assignments and schema.without_reference().assignments == []
    empty = schema.model_copy(update={"assignments": []})
    assert generate_shift(schema)[0] == generate_shift(empty)[0]


@pytest.mark.parametrize("seed", range(3))
def test_solves_synthetic_day_without_violation(seed):
    schema = generate(seed)
    shift, plan = generate_shift(schema)
    r = evaluate(schema, shift)
    assert r.hard.total == plan.shortages == 0
    # 手本は必ず条件を満たす。人数の点は、最適化した方が手本以上になる
    base = evaluate(schema, schema.assignments)
    score = lambda x: next(i.satisfaction for i in x.soft.items if i.type == "staff_opt")
    assert plan.soft_optimal and score(r) >= score(base)


def test_44th_day1_minimum_shortage(schema):
    """44th の条件では、最低人数を割るタスク × コマを52より減らせない(証明済みの下限)。"""
    shift, plan = generate_shift(schema)
    r = evaluate(schema, shift)
    assert plan.shortages == plan.shortage_bound == 52
    assert Counter(r.hard.counts) == {"uniqueness": 0, "availability": 0, "staff_min": 52,
                                      "staff_max": 0, "level_fit": 0}
    assert r.hard.assigned_outside_window == r.hard.assigned_out_of_scope == 0
