"""方式B: 宣言の検証と、コンパイラのテスト。"""

from collections import Counter

import pytest

from seeft_eval.config import load_config
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.report import evaluate
from seeft_eval.soft_scores import rest_pattern
from seeft_method_b.compiler import ALWAYS_ON, COMPILERS, CROSS_SLOT, plan_headcount
from seeft_method_b.declarations import (
    PARAMS, ROSTER_PARAMS, DeclarationError, parse_declarations)
from seeft_method_b.roster import AWAY, IDLE, _initial, _Search, summarize_rest
from seeft_method_b.run import default_declarations, generate_shift, shortages_by_meals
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
    shift, plan = generate_shift(schema, declarations, time_limit=5, steps=2000)
    placed = {a.person_id: a.task_id for a in shift if a.status == "assigned"}
    return placed, plan, run_hard_checks(schema, shift)


def test_every_declared_type_has_a_compiler():
    assert PARAMS.keys() == COMPILERS.keys() | ALWAYS_ON | CROSS_SLOT | ROSTER_PARAMS.keys()


def test_reaches_target_headcount():
    placed, plan, hard = solve(make_schema(dict(task_id="T", min_staff=1, opt_staff=2)))
    assert len(placed) == 2 and hard.feasible and plan.soft_optimal


def test_one_person_cannot_cover_two_tasks():
    tasks = [dict(task_id=t, min_staff=2) for t in "TU"]
    placed, plan, hard = solve(make_schema(*tasks))
    assert plan.shortages == plan.shortage_bound == hard.total == 1
    assert len(placed) <= 3


def test_shortage_is_shared_instead_of_emptying_one_task():
    """30人必要なところに24人。件数だけなら、大きい業務だけを14人にするのが最小。"""
    s = make_schema(dict(task_id="big", min_staff=20), *[dict(task_id=t, min_staff=5) for t in "TU"])
    s.people = [Person(person_id=f"P{i}", name=f"P{i}", bureau="総務局") for i in range(24)]
    shift, plan = generate_shift(s, steps=2000)
    assert Counter(a.task_id for a in shift if a.task_id) == {"big": 16, "T": 4, "U": 4}
    assert plan.fewest == 1 and plan.shortages == plan.shortage_bound == 3
    assert run_hard_checks(s, shift).far_short == [0, 0]


def test_absence_is_respected_even_if_not_declared():
    schema = make_schema(dict(task_id="T", opt_staff=3), away="A")
    declared = [d for d in default_declarations(schema) if d.type != "availability"]
    placed, _, hard = solve(schema, declared)
    assert set(placed) == {"B", "X"} and hard.feasible


def test_level3_uses_only_the_owner_bureau():
    placed, plan, hard = solve(make_schema(dict(task_id="T", level=3, min_staff=3)))
    assert "X" not in placed
    assert plan.shortages == 1 and hard.counts["level_fit"] == 0


@pytest.mark.parametrize("level", [2, 3])
def test_task_owned_by_an_unknown_bureau_does_not_stop_the_rest(level):
    """タスクマスタの管轄の書き間違い。その業務だけ誰も入れず、ほかは組む。"""
    placed, plan, hard = solve(make_schema(
        dict(task_id="T", level=level, min_staff=1, owner_bureau="架空局"), dict(task_id="U", min_staff=2)))
    assert set(placed.values()) == {"U"} and plan.shortages == hard.total == 1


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
        {"constraint_id": "3", "type": "keyman", "hardness": "soft"},
        {"constraint_id": "4", "type": "staff_opt", "hardness": "hard",
         "params": {"task_id": "T", "n": 1}},
        {"constraint_id": "5", "type": "level_fit", "hardness": "hard",
         "params": {"task_id": "T", "level": 3, "owner_bureau": "架空局"}},
        {"type": "uniqueness"},
        {"constraint_id": "7", "type": "fatigue", "hardness": "soft",
         "params": {"max_consecutive_slots": 12, "over_limit_score": 0.5, "zero_at_slots": 32}},
        {"constraint_id": "8", "type": "fatigue", "hardness": "soft",
         "params": {"max_consecutive_slots": 0, "over_limit_score": 0.5, "zero_at_slots": 32}},
    ]
    with pytest.raises(DeclarationError) as e:
        parse_declarations(bad, schema)
    text = "\n".join(e.value.errors)
    for word in ("T999", "重複", "): n - ", "keyman",
                 "soft で宣言", "架空局", "6件目", "1件だけ", "max_consecutive_slots"):
        assert word in text


def test_result_is_reproducible_and_ignores_the_reference():
    schema = generate(0)
    assert schema.assignments and schema.without_reference().assignments == []
    empty = schema.model_copy(update={"assignments": []})
    assert generate_shift(schema, steps=20000)[0] == generate_shift(empty, steps=20000)[0]


@pytest.mark.parametrize("seed", range(3))
def test_solves_synthetic_day_without_violation(seed):
    schema = generate(seed)
    shift, plan = generate_shift(schema, steps=0)
    r = evaluate(schema, shift)
    assert r.hard.total == plan.shortages == 0
    # 手本は必ず条件を満たす。人数の点は、最適化した方が手本以上になる
    base = evaluate(schema, schema.assignments)
    score = lambda x: next(i.satisfaction for i in x.soft.items if i.type == "staff_opt")
    assert plan.soft_optimal and score(r) >= score(base)


def test_44th_day1_minimum_shortage(schema):
    """44th の条件では、最低人数を割るタスク × コマを54より減らせない(証明済みの下限)。

    ただし54にすると、44件が最低人数の半分に届かない。半分に届かないものをなくすと172になる。"""
    shift, plan = generate_shift(schema, steps=100_000)
    r = evaluate(schema, shift)
    assert plan.fewest == 54 and plan.shortages == plan.shortage_bound == 172
    assert r.hard.far_short == [0, 74]
    assert Counter(r.hard.counts) == {"uniqueness": 0, "availability": 0, "staff_min": 172,
                                      "staff_max": 0, "level_fit": 0, "meal": 0, "person": 0, "member": 0}
    assert r.hard.assigned_outside_window == r.hard.assigned_out_of_scope == 0


# ---- 個人の割り当て(roster.py) ----

def search_of(schema, steps=0, declarations=None):
    schema = schema.without_reference()
    constraints = parse_declarations(declarations or default_declarations(schema), schema)
    ctx = EvalContext(schema, [])
    search = _Search(ctx, constraints, staff_weight=load_config().weights["staff_opt"])
    plan = plan_headcount(schema, constraints)
    search.load(_initial(ctx, plan), plan.meals)
    search.run(steps, seed=0)
    return search


def assert_matches_a_recount(s):
    """差分で更新した値が、同じ予定を最初から読み込み直した値と一致する。"""
    placed, meals = {}, {}
    for p, row in zip(s.people, s.rows):
        for sid, v in zip(s.slots, row):
            if v >= 0:
                placed[p.person_id, sid] = s.tasks[v].task_id
            elif v < AWAY:
                meals[p.person_id, sid] = s.meal_ids[AWAY - 1 - v]
    fresh = _Search(s.ctx, s.constraints, staff_weight=load_config().weights["staff_opt"])
    fresh.load(placed, meals)
    for name in ("rows", "count", "owners", "stay", "near", "spread", "total_load", "rest"):
        assert getattr(s, name) == getattr(fresh, name), name


def day(**hours):
    """{タスク名: (開始, 終了)} を、時刻(6時始まり)で並べた1日。"""
    row = [IDLE] * len(SLOTS)
    for tid, (start, end) in hours.items():
        at = slice(round((start - 6) * 4), round((end - 6) * 4))
        row[at] = ["TUV".index(tid)] * (at.stop - at.start)
    return row


@pytest.fixture
def three_places():
    """A の1日を手で組むための、場所の違う3つの業務。"""
    return search_of(make_schema(*[dict(task_id=t, min_staff=0, opt_staff=1, work_place=t,
                                        end_time="24:00") for t in "TUV"]))


@pytest.mark.parametrize("hours, rests", [
    (dict(T=(8, 10), U=(11, 13), V=(14, 16)), [(10, 11), (13, 14)]),
    (dict(T=(8, 10), U=(11.5, 13)), [(10.25, 11.25)]),         # 余りは移動に使う
    (dict(T=(8, 10), U=(15, 17)), [(10.25, 12.25)]),           # 空きが長くても計2時間まで
    (dict(T=(8, 10), U=(10.75, 13)), []),                      # 45分では休憩にならない
    (dict(T=(8, 8.5), U=(9.5, 17)), []),                       # 30分働いただけの後は数えない
    (dict(T=(8, 10), U=(11, 11.5)), [(10, 11)]),               # 後の仕事は短くてもよい
    (dict(T=(8, 16)), []),                                     # 仕事の前後は休憩ではない
])
def test_break_is_between_work(three_places, hours, rests):
    row = day(**hours)
    slots = {s for a, b in rests for s in range(int((a - 6) * 4), int((b - 6) * 4))}
    assert three_places.breaks(row) == slots
    assert three_places.person(0, row).blocks * 4 == len(slots)


def test_costs_grow_with_strain(three_places):
    cost = lambda **hours: three_places.person(0, day(**hours)).cost
    rested = cost(T=(8, 11), U=(12, 15), V=(16, 18))
    assert rested < cost(T=(8, 11), U=(11, 14), V=(16, 18))         # 移動時間がない
    # 上限を超えるほど重い。15分の空きでは連続稼働は途切れない
    assert cost(T=(8, 12)) < cost(T=(8, 13)) < cost(T=(8, 15))
    assert cost(T=(8, 11), U=(11.25, 14.25)) > cost(T=(8, 11), U=(12, 15))
    # 細切れは、同じ稼働時間のまとまった仕事より重い
    assert cost(T=(8, 8.5), U=(8.75, 9.25), V=(9.5, 10)) > cost(T=(8, 9.5))


@pytest.mark.parametrize("seed", range(2))
def test_incremental_values_match_a_recount(seed):
    """差分で更新した値が、最初から数え直した値と一致する。"""
    schema = generate(seed)
    s = search_of(schema, steps=30_000)
    assert_matches_a_recount(s)
    # 採点と同じ式の項目は、採点の結果とも一致する
    items = {i.type: i for i in evaluate(schema, s.assignments()).soft.items}
    lost = lambda t: items[t].weight - items[t].points
    assert s.balance_cost(s.spread, s.total_load) == pytest.approx(lost("load_balance"))
    assert s.rest_cost == pytest.approx(lost("break_fairness"))
    ctx = EvalContext(schema, s.assignments())
    for p in s.workers:
        stretches, breaks = rest_pattern(ctx.day(s.people[p].person_id))
        assert (s.state[p].longest, s.state[p].blocks * 4) == (max(stretches), sum(breaks))
    tired = sum(min(1, s.strain[s.state[p].longest]) for p in s.workers) / len(s.workers)
    assert tired * items["fatigue"].weight == pytest.approx(lost("fatigue"))
    staff = sum(s.staff_cost[t][s.count[t][i]] for t, a in enumerate(s.active) for i in a)
    assert staff == pytest.approx(lost("staff_opt"))


@pytest.mark.parametrize("seed", range(2))
def test_rearranging_improves_without_breaking_rules(seed):
    schema = generate(seed)
    before, after = (evaluate(schema, generate_shift(schema, steps=n)[0]) for n in (0, 150_000))
    assert before.hard.total == after.hard.total == 0
    assert after.soft.score > before.soft.score + 10
    s, t = ({i.type: i.satisfaction for i in r.soft.items} for r in (before, after))
    assert t["break"] > s["break"] and t["warp"] > s["warp"] and t["fatigue"] > s["fatigue"]


def test_rearranging_with_people_in_two_bureaus():
    """兼任の人は、どちらの局の業務でも担当局の人に数える。動かしても、数え方はずれず、条件も破らない。"""
    schema = generate(0)
    names = sorted(schema.bureaus)
    for i, p in enumerate(schema.people):
        if i % 4 == 0:
            p.bureau = f"{p.bureau}, {names[i % len(names)]}"
    assert any("," in p.bureau for p in schema.people) and sorted(schema.bureaus) == names
    s = search_of(schema, steps=60_000)
    assert_matches_a_recount(s)
    assert evaluate(schema, s.assignments()).hard.total == 0


def test_undeclared_type_is_ignored():
    """宣言しなければ考慮しない。休憩を宣言しなければ、休憩は置かれない。"""
    schema = generate(0)
    declared = [c for c in default_declarations(schema) if c.type not in ("break", "break_fairness")]
    shift, _ = generate_shift(schema, declared, steps=5000)
    assert not any(a.status == "break" for a in shift)


def test_rest_summary_counts_people_without_rest():
    schema = make_schema(dict(task_id="T", level=3, min_staff=2, end_time="12:00"))
    rest = summarize_rest(schema, generate_shift(schema, steps=2000)[0])
    assert (rest.targets, rest.rested, rest.overworked) == (2, 0, {"総務局": 2})


def test_44th_day1_rearranged(schema):
    shift, _ = generate_shift(schema, steps=300_000)
    r = evaluate(schema, shift)
    assert r.hard.counts["staff_min"] == r.hard.total == 172  # 休憩のために最低人数を割らない
    assert r.soft.score > 75


# ---- 食事 ----

def meal(**kw):
    return dict(task_id="M", name="朝 食事 (1日目)", owner_bureau="実行委員", is_cross_bureau=True,
                min_staff=1, opt_staff=1, max_staff=1, **{"end_time": "07:00", **kw})


def meals_of(shift):
    """人 → 食べているコマの番号"""
    out = {}
    for a in shift:
        if a.task_id == "M":
            out.setdefault(a.person_id, []).append(SLOTS.index(a.slot_id))
    return out


def test_everyone_eats_once_in_turns():
    """1名が必要な業務を止めないように、交代で食べる。"""
    schema = make_schema(meal(), dict(task_id="T", level=3, min_staff=1, end_time="07:00"))
    shift, plan = generate_shift(schema, steps=3000)
    ate = meals_of(shift)
    assert ate.keys() == {"A", "B", "X"}
    assert all(b - a == 1 for a, b in ate.values())
    assert run_hard_checks(schema, shift).feasible and plan.shortages == 0
    assert set(ate["A"]).isdisjoint(ate["B"])


def test_meal_comes_before_minimum_staff():
    """両立しないときは食事を優先し、不足がこれ以上減らないことを証明する。"""
    schema = make_schema(meal(), dict(task_id="T", level=3, min_staff=2, end_time="07:00"))
    constraints = default_declarations(schema)
    shift, plan = generate_shift(schema, steps=3000)
    hard = run_hard_checks(schema, shift)
    # 2人が同時に食べれば不足は2コマで済むが、誰もいなくなる。交代で食べて、いつも1人は残す
    assert plan.shortages == plan.shortage_bound == hard.total == hard.counts["staff_min"] == 4
    assert plan.fewest == 2 and hard.far_short == [0, 4]
    more, where = shortages_by_meals(schema, constraints, plan)
    assert more == 4 and len(where) == 1 and where[0].startswith("T(")


def test_absent_person_does_not_eat():
    schema = make_schema(meal(end_time="06:30"), dict(task_id="T", min_staff=1, start_time="07:00",
                                                      end_time="08:00"), away="A")
    shift, _ = generate_shift(schema, steps=1000)
    assert meals_of(shift).keys() == {"B", "X"} and run_hard_checks(schema, shift).feasible


def test_meals_in_overlapping_windows_do_not_collide():
    schema = make_schema(meal(end_time="08:00"),
                         {**meal(end_time="08:00"), "task_id": "N", "name": "昼食"})
    shift, plan = generate_shift(schema, steps=3000)
    eaten = Counter((a.person_id, a.task_id) for a in shift if a.task_id)
    assert eaten == {(p, t): 2 for p in "ABX" for t in "MN"}
    assert plan.shortage_bound <= plan.shortages


def test_shortages_in_overlapping_meal_windows_are_counted_once():
    schema = make_schema(meal(), {**meal(), "task_id": "N", "name": "昼食"},
                         dict(task_id="T", min_staff=2, end_time="07:00"))
    plan = plan_headcount(schema, default_declarations(schema))
    assert 0 < plan.fewest <= plan.shortages <= 4  # 4コマしかない


@pytest.mark.parametrize("seed", range(2))
def test_meals_survive_rearranging(seed):
    schema = generate(seed)
    schema.tasks += [Task(**{**meal(), "task_id": t, "name": n, "start_time": a, "end_time": b})
                     for t, n, a, b in (("M1", "昼食", "12:00", "14:00"),
                                        ("M2", "夕食", "17:00", "19:00"))]
    s = search_of(schema, steps=40_000)
    shift = s.assignments()
    r = evaluate(schema, shift)
    assert r.hard.counts["meal"] == r.hard.counts["availability"] == 0
    eaten = Counter((a.person_id, a.task_id) for a in shift if a.task_id in ("M1", "M2"))
    assert set(eaten.values()) == {2}
    assert r.hard.assigned_outside_window == 0
    # 食事が入っても、差分で更新した値は数え直した値と一致する
    ctx = EvalContext(schema, shift)
    for p in s.workers:
        stretches, breaks = rest_pattern(ctx.day(s.people[p].person_id))
        assert (s.state[p].longest, s.state[p].blocks * 4) == (max(stretches), sum(breaks))
        assert s.state[p].load == ctx.day(s.people[p].person_id).count("assigned")
    assert_matches_a_recount(s)
