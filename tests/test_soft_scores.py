"""soft_scores の単体テスト。実データは使わない。"""

import pytest
import yaml
from pydantic import ValidationError

from seeft_eval.config import DEFAULT_CONFIG, ScoringConfig, load_config
from seeft_eval.soft_scores import SCORERS, gini, run_soft_scores
from seeft_normalize.schema import (
    Assignment, Availability, IntermediateSchema, Person, Task)
from seeft_normalize.slots import build_slots

SLOTS = [s.slot_id for s in build_slots("1日目")]
CODE = {"b": "break", "s": "standby", "x": "unavailable", ".": "unassigned"}


def make_schema(tasks=(), people=None, unavailable=()):
    return IntermediateSchema(
        people=people or [Person(person_id=p, name=p, bureau="総務局") for p in "ABC"],
        tasks=[Task(**{"owner_bureau": "総務局", "name": t["task_id"], **t}) for t in tasks],
        slots=build_slots("1日目"),
        availability=[Availability(person_id=p, slot_id=SLOTS[i], available=False)
                      for p, i in unavailable])


def shift(**days):
    """1文字 = 1コマ。大文字はタスクID、b=休憩 s=院講待機 x=不在 .=空き。"""
    return [Assignment(person_id=pid, slot_id=SLOTS[i], status=CODE.get(ch, "assigned"),
                       task_id=None if ch in CODE else ch)
            for pid, day in days.items() for i, ch in enumerate(day)]


def raw_config(**changes):
    return {**yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8")), **changes}


def item(type_, schema, assignments, **changes):
    r = run_soft_scores(schema, assignments, ScoringConfig.model_validate(raw_config(**changes)))
    return next(i for i in r.items if i.type == type_)


@pytest.mark.parametrize("worked, expected", [(18, 1.0), (36, 1.0), (54, 0.5), (72, 0.0)])
def test_wish_drops_above_half_load(worked, expected):
    assert item("wish", make_schema(), shift(A="T" * worked)).satisfaction == pytest.approx(expected)


def test_wish_is_relative_to_available_slots():
    schema = make_schema(unavailable=[("A", i) for i in range(36, 72)])
    assert item("wish", schema, shift(A="T" * 27)).satisfaction == pytest.approx(0.5)


@pytest.mark.parametrize("heads, expected", [(0, 0), (1, 0.5), (2, 1), (3, 0.5)])
def test_staff_opt(heads, expected):
    schema = make_schema([dict(task_id="T", opt_staff=2, start_time="06:00", end_time="06:15")])
    r = item("staff_opt", schema, shift(**{p: "T" for p in "ABC"[:heads]}))
    assert (r.satisfaction, r.n) == (expected, 1)


@pytest.mark.parametrize("day, ok", [
    ("TTTTbbbb" * 2 + "TTTT", 1), ("TTTT" + "b" * 8 + "TTTT", 1),
    ("TTTTbbbbTTTT", 0), ("TTTTbb" * 5, 0),
    ("TTTT" + "b" * 8, 0), ("b" * 8 + "TTTT", 0),    # 仕事の後や前の休みは休憩に数えない
    ("TT" + "b" * 8 + "T" * 30, 0),                  # 30分働いただけの後も数えない
    ("TTTT" + "b" * 8 + "TT", 1),                    # 後の仕事は短くてもよい
    ("TT" + "bbbb" + "TT" + "b" * 8 + "T", 1),       # それまでの合計が1時間あればよい
    ("TTTTbbbbxxxxTTTTbbbbTTTT", 1), ("TTTTxxxxbbbbxxxx", 0)])
def test_break_needs_two_full_hours(day, ok):
    assert item("break", make_schema(), shift(A=day)).satisfaction == ok


def test_break_is_weighted_by_load():
    r = item("break", make_schema(), shift(A="T" * 24, B="TTTT" + "b" * 8 + "TTTT"))
    assert r.satisfaction == pytest.approx(1 / 4)


@pytest.mark.parametrize("kw", [{"role": ["副局長"]}, {"is_alumni_lead": True},
                                {"is_rest_exempt": True}])
def test_break_excludes_executives(kw):
    people = [Person(person_id="A", name="A", bureau="総務局", **kw),
              Person(person_id="B", name="B", bureau="総務局", role=["部門長"])]
    r = item("break", make_schema(people=people), shift(A="T", B="TTTT" + "b" * 8 + "TTTT"))
    assert (r.satisfaction, r.n) == (1, 1)


def test_break_fairness_prefers_even_distribution():
    even = item("break_fairness", make_schema(), shift(A="TTTTbbbbTTTT", B="TTTTbbbbTTTT"))
    uneven = item("break_fairness", make_schema(), shift(A="T" * 8, B="TTTT" + "b" * 8 + "TTTT"))
    assert even.satisfaction == pytest.approx(0.6 + 0.4 * 0.5)
    assert uneven.satisfaction < even.satisfaction


def test_no_break_at_all_is_not_fair():
    assert item("break_fairness", make_schema(), shift(A="T", B="T")).satisfaction == 0


PLACES = [dict(task_id="P", work_place="体育館"), dict(task_id="Q", work_place="講義棟"),
          dict(task_id="R", work_place="会場全体"), dict(task_id="M", meet_place="体育館")]


@pytest.mark.parametrize("day, satisfaction, n", [
    ("PQ", 0, 1), ("PbQ", 1, 1), ("PsQ", 1, 1), ("P.Q", 1, 1),
    ("PxQ", 0, 1),        # 不在は移動コマではない
    ("PRP", 1, 0), ("PM", 1, 0),   # 場所が特定できない / 集合場所で補って同じ場所
    ("PZQ", 1, 0),        # 対象外タスクを挟むと判定しない
])
def test_warp(day, satisfaction, n):
    r = item("warp", make_schema(PLACES), shift(A=day))
    assert (r.satisfaction, r.n) == (satisfaction, n)


def test_warp_exemptions():
    events = [dict(task_id="P", name="縁日 運営", work_place="体育館"),
              dict(task_id="Q", name="musinuts 運営", work_place="講義棟")]
    assert item("warp", make_schema(events), shift(A="PQ")).n == 0
    events[1]["owner_bureau"] = "企画局"
    assert item("warp", make_schema(events), shift(A="PQ")).n == 1
    warp = {**raw_config()["warp"], "near_places": {"中央": ["体育館", "講義棟"]}}
    assert item("warp", make_schema(events), shift(A="PQ"), warp=warp).n == 0


@pytest.mark.parametrize("a, b, satisfaction, n", [
    ("TT.", ".TT", 1, 1),  # 1コマ被せて交代
    ("T..", ".TT", 0, 1),  # 被せずに入れ替わり
    ("TTT", "TTT", 1, 0),  # 交代なし
])
def test_handover(a, b, satisfaction, n):
    schema = make_schema([dict(task_id="T", start_time="06:00", end_time="06:45")])
    r = item("handover", schema, shift(A=a, B=b))
    assert (r.satisfaction, r.n) == (satisfaction, n)


def test_load_balance():
    assert item("load_balance", make_schema(), shift(A="TT", B="TT")).satisfaction == 1
    assert item("load_balance", make_schema(), shift(A="TTT", B="T")).satisfaction == 0.75


@pytest.mark.parametrize("day, expected", [
    ("T" * 16, 1), ("T" * 17, 0.5 * 15 / 16), ("T" * 24, 0.25), ("T" * 32, 0), ("T" * 60, 0),
    ("T" * 12 + "b" + "T" * 12, 0.25),            # 15分の休みや移動では途切れない
    ("T" * 16 + "bbbb" + "T" * 16, 1), ("T" * 16 + "...." + "T" * 16, 1),
    ("T" * 16 + "x" + "T" * 16, 1),               # 不在の間は働いていない
])
def test_fatigue_counts_until_a_one_hour_rest(day, expected):
    assert item("fatigue", make_schema(), shift(A=day)).satisfaction == pytest.approx(expected)


@pytest.mark.parametrize("day, expected, n", [
    ("PPPP", 1, 1), ("PP", 0.5, 1), ("PQPQ", 0.25, 4),
    ("SS", 1, 1), ("S", 0.5, 1),             # もともと30分の業務は、30分続ければよい
    ("PPPPMMPPPP", 1, 2),                    # 食事は仕事に数えない
    ("PPPPZQQQQ", 1, 2),                     # 対象外のタスクは判定しない
    ("PPbbbbPP", 0.5, 2),                    # 休憩を挟めば別の1回と数える
])
def test_stint(day, expected, n):
    tasks = [dict(task_id=t, start_time="06:00", end_time="12:00") for t in "PQ"] + [
        dict(task_id="S", start_time="06:00", end_time="06:30"),
        dict(task_id="M", name="朝 食事", start_time="06:00", end_time="12:00")]
    r = item("stint", make_schema(tasks), shift(A=day))
    assert (r.satisfaction, r.n) == (expected, n)


def test_meal_is_neither_work_nor_rest():
    schema = make_schema([dict(task_id="T", start_time="06:00", end_time="18:00", opt_staff=1),
                          dict(task_id="M", name="昼食(準備日)", start_time="06:00", end_time="18:00",
                               opt_staff=1)])
    s = {t: item(t, schema, shift(A="T" * 12 + "MM" + "T" * 12)) for t in SCORERS}
    assert s["fatigue"].satisfaction == pytest.approx(0.25)   # 30分の食事では、休んだことにならない
    assert s["staff_opt"].satisfaction == pytest.approx(24 / 48) and s["staff_opt"].n == 48
    assert s["stint"].n == 2 and s["break"].satisfaction == 0
    # 食事と空きを合わせて1時間あれば、休みになる
    assert item("fatigue", schema, shift(A="T" * 12 + "MM.." + "T" * 12)).satisfaction == 1
    assert item("load_balance", schema, shift(A="TT", B="MM")).n == 1  # 食事だけの人は出勤者でない


@pytest.mark.parametrize("name, is_meal", [
    ("朝 食事 (1日目)", True), ("昼食(準備日)", True), ("夜食", True),
    ("夜ご飯準備・管理・片付け", False), ("食事配布", False), ("夕食準備(1日目)", False)])
def test_meal_names(name, is_meal):
    assert make_schema().is_meal(Task(task_id="T", name=name)) == is_meal


def test_gini():
    assert gini([5, 5, 5]) == pytest.approx(0)
    assert gini([0, 0, 0, 1]) == pytest.approx(0.75)


def test_non_attendance_is_not_work():
    """不参加の申請(unavailable)だけの人は、出勤者に数えない(SCORING.md §7-3)。"""
    assert item("load_balance", make_schema(), shift(A="T", B="xxxx")).n == 1


def test_score_is_weighted_sum():
    r = run_soft_scores(make_schema(), shift(A="T"))
    assert {i.type for i in r.items} == set(SCORERS)
    assert r.score == pytest.approx(sum(i.weight * i.satisfaction for i in r.items))
    assert all(0 <= i.satisfaction <= 1 for i in r.items)


def test_config_is_validated():
    weights = raw_config()["weights"]
    for bad in ({**weights, "wish": 30}, {k: v for k, v in weights.items() if k != "wish"},
                {**weights, "wish": -1, "warp": 41}):
        with pytest.raises(ValidationError):
            ScoringConfig.model_validate(raw_config(weights=bad))
    with pytest.raises(ValidationError):
        ScoringConfig.model_validate(raw_config(fatigue={**raw_config()["fatigue"], "max_consecutive": 16}))
    with pytest.raises(ValidationError, match="zero_at_slots"):
        ScoringConfig.model_validate(raw_config(
            fatigue={**raw_config()["fatigue"], "zero_at_slots": 16}))


def test_config_hash_changes_with_values():
    changed = ScoringConfig.model_validate(raw_config(
        fatigue={**raw_config()["fatigue"], "max_consecutive_slots": 12}))
    assert load_config().hash == load_config().hash != changed.hash
