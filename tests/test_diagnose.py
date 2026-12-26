"""ルールの診断のテスト。

特定の年の崩れ方に頼っていないことを確かめるため、矛盾のないダミーデータに
いろいろな崩れ方を入れ、診断とソルバーの結論が一致するかを見る。
"""

import random

import pytest

from seeft_diagnose.capacity import ALL, Capacity
from seeft_diagnose.diagnose import diagnose, to_markdown
from seeft_diagnose.fixes import Fix, apply_fixes
from seeft_eval.hard_checks import run_hard_checks
from seeft_method_b.run import generate_shift
from seeft_normalize.schema import (
    Assignment, Availability, IntermediateSchema, Person, Task)
from seeft_normalize.slots import build_slots
from seeft_synth.generate import generate

SLOTS = [s.slot_id for s in build_slots("1日目")]


def make_schema(*tasks, away=(), reference=()):
    """総務局3名(A・B・C)と企画局1名(X)。タスクは既定で 6:00–6:30 の L3。"""
    people = [Person(person_id=p, name=p, bureau="企画局" if p == "X" else "総務局")
              for p in "ABCX"]
    return IntermediateSchema(
        people=people,
        tasks=[Task(**{"name": f"業務{t['task_id']}", "owner_bureau": "総務局", "level": 3,
                       "start_time": "06:00", "end_time": "06:30", "min_staff": 1,
                       "opt_staff": 9, "max_staff": 9, **t}) for t in tasks],
        slots=build_slots("1日目"), assignments=list(reference),
        availability=[Availability(person_id=p.person_id, slot_id=s,
                                   available=(p.person_id, i) not in away)
                      for p in people for i, s in enumerate(SLOTS)])


def kinds(schema, **kw):
    return [(f.kind, f.ask) for f in diagnose(schema, **kw)]


# --- 崩れ方。どれも「矛盾が起きうる」変え方で、44th に合わせたものではない ---

def inflate_one_bureau(s, rng):
    bureau = rng.choice(sorted({p.bureau for p in s.people}))
    for t in s.tasks:
        if t.owner_bureau == bureau:
            t.min_staff = t.min_staff * 3 + 2


def inflate_random_tasks(s, rng):
    for t in rng.sample(s.tasks, 25):
        t.min_staff += rng.randint(3, 15)


def crowd_into_one_hour(s, rng):
    for t in rng.sample(s.tasks, 130):
        t.start_time, t.end_time = "13:00", "14:00"
        t.min_staff = t.opt_staff + 1


def many_people_drop_out(s, rng):
    gone = {p.person_id for p in rng.sample(s.people, 220)}
    for a in s.availability:
        if a.person_id in gone:
            a.available = False


def everything_needs_the_owner(s, rng):
    for t in s.tasks:
        t.level, t.min_staff = 3, t.min_staff + 4


FLAWS = [inflate_one_bureau, inflate_random_tasks, crowd_into_one_hour,
         many_people_drop_out, everything_needs_the_owner]


@pytest.mark.parametrize("flaw", FLAWS)
@pytest.mark.parametrize("seed", range(2))
def test_contradiction_agrees_with_the_solver(flaw, seed):
    """診断が矛盾とした全コマで、ソルバーも不足を出し、ほかのコマでは出さない。"""
    s = generate(seed)
    flaw(s, random.Random(seed))
    for t in s.tasks:
        t.opt_staff, t.max_staff = max(t.opt_staff, t.min_staff), max(t.max_staff, t.min_staff)
    found = {x for f in diagnose(s) if f.kind == "contradiction" for x in f.slots}
    shift, plan = generate_shift(s, steps=0)
    short = {v.slot_id for v in run_hard_checks(s, shift).violations if v.type == "staff_min"}
    assert found and found == short
    assert plan.shortages == plan.shortage_bound


@pytest.mark.parametrize("seed", range(10))
def test_consistent_rules_have_no_contradiction(seed):
    assert not [f for f in diagnose(generate(seed)) if f.kind in ("contradiction", "missing")]


def test_points_to_the_bureau_and_suggests_working_fixes():
    s = make_schema(dict(task_id="T", min_staff=3), dict(task_id="U", min_staff=1))
    f, = [x for x in diagnose(s) if x.kind == "contradiction"]
    assert f.ask == "総務局" and f.task_ids == ["T", "U"] and f.size == 2
    assert "06:00〜06:30 総務局の人が最大1名足りない" == f.title
    assert "最低人数を 3名 → 2名" in f.options[0] and "レベル2" in f.options[1]
    # 候補のとおりに直すと、本当に解消する
    for change in ({"min_staff": 2}, {"level": 2}):
        fixed = apply_fixes(s, [Fix(task_id="T", reason="確認済み", **change)])
        assert ("contradiction", "総務局") not in kinds(fixed)


def test_shortage_across_all_bureaus():
    s = make_schema(*[dict(task_id=t, level=1, min_staff=3) for t in "TU"])
    assert ("contradiction", ALL) in kinds(s) and ("contradiction", "総務局") not in kinds(s)


def test_level2_needs_one_owner_per_task():
    s = make_schema(*[dict(task_id=t, level=2, min_staff=1) for t in "TUVW"])
    assert ("contradiction", "総務局") in kinds(s)


def test_says_so_when_no_single_fix_is_enough():
    s = make_schema(*[dict(task_id=t, min_staff=2) for t in "TUVW"])
    f, = [x for x in diagnose(s) if x.ask == "総務局" and x.kind == "contradiction"]
    assert len(f.options) == 1 and "最大5名分" in f.options[0]


@pytest.mark.parametrize("broken, words", [
    ({"start_time": None}, "空欄"), ({"end_time": "05:00"}, "以前"),
    ({"min_staff": None}, "人数が空欄"), ({"opt_staff": 0}, "大小が逆"),
    ({"owner_bureau": None}, "管轄局が空欄"), ({"owner_bureau": "架空局"}, "名簿にない"),
    ({"level": None}, "レベルが空欄"),
    ({"staff_raw": {"fixed": {"from": [5, 3, 3], "to": [3, 3, 3]}}}, "みなしている"),
])
def test_missing_values_become_questions(broken, words):
    found = [f for f in diagnose(make_schema(dict(task_id="T", **broken))) if f.kind == "missing"]
    assert len(found) == 1 and words in "".join(found[0].facts)


def test_person_without_availability_is_reported():
    s = make_schema()
    s.availability = [a for a in s.availability if a.person_id != "X"]
    f, = diagnose(s)
    assert "1名" in f.title and "X" in f.facts[0]


def test_tight_period():
    s = make_schema(dict(task_id="T", min_staff=3, end_time="08:00"))
    assert kinds(s) == [("tight", "総務局")]
    assert kinds(make_schema(dict(task_id="T", min_staff=3, end_time="07:45"))) == []


def test_past_is_used_only_when_asked():
    past = [Assignment(person_id="A", slot_id=SLOTS[i], status="assigned", task_id="T")
            for i in range(2)]
    s = make_schema(dict(task_id="T", min_staff=2), dict(task_id="U"), reference=past)
    assert kinds(s) == []
    found = {f.task_ids[0]: f for f in diagnose(s, use_past=True)}
    assert "中央値は1名" in found["T"].facts[0] and "誰も入っていない" in found["U"].facts[0]


def test_fixes_keep_the_original_and_leave_a_record():
    s = make_schema(dict(task_id="T", min_staff=3))
    fixed = apply_fixes(s, [Fix(task_id="T", min_staff=1, reason="総務局に確認")])
    assert (s.tasks[0].min_staff, fixed.tasks[0].min_staff) == (3, 1)
    assert fixed.meta["rule_fixes"] == [
        {"task_id": "T", "reason": "総務局に確認", "from": {"min_staff": 3}, "to": {"min_staff": 1}}]


@pytest.mark.parametrize("fix, message", [
    (dict(task_id="Z", min_staff=1), "対象のタスクにない"),
    (dict(task_id="T"), "変更する項目がない"),
    (dict(task_id="T", max_staff=0), "大小が逆"),
])
def test_bad_fixes_are_rejected(fix, message):
    with pytest.raises(ValueError, match=message):
        apply_fixes(make_schema(dict(task_id="T")), [Fix(reason="確認", **fix)])


def test_markdown_groups_by_who_to_ask():
    text = to_markdown(diagnose(make_schema(dict(task_id="T", min_staff=4))))
    assert text.index("## 総務局") < text.index("【矛盾】") < text.index("**質問**")
    assert "すべて満たせる" in to_markdown([])


def test_44th_day1(schema):
    f = [x for x in diagnose(schema) if x.kind == "contradiction"]
    assert [(x.ask, len(x.slots)) for x in f] == [("総務局", 36), ("総務局", 1), ("制作局", 2)]


@pytest.mark.parametrize("end, word", [
    ("07:00", None), ("06:30", "交代で食べられない"), ("06:15", "より短い"), ("18:00", "12時間ある"), ("05:00", "逆になっている")])
def test_meal_registration_is_confirmed_once(end, word):
    s = make_schema(dict(task_id="M", name="朝 食事", opt_staff=1, max_staff=1,
                         end_time=end))
    f, = diagnose(s)
    assert f.kind == "missing" and "全員が、1人30分ずつ" in f.facts[-1]
    assert len(f.facts) == (2 if word else 1) and (not word or word in f.facts[0])
    kept = apply_fixes(s, [Fix(task_id="M", keep=True, reason="確認")])
    dropped = apply_fixes(s, [Fix(task_id="M", min_staff=0, opt_staff=0, max_staff=0, reason="なし")])
    assert diagnose(kept) == diagnose(dropped) == []
    # 時刻を直した回答の後は、直した時刻におかしな点があるときだけ聞く
    fixed = apply_fixes(s, [Fix(task_id="M", start_time="06:00", end_time="07:00", reason="訂正")])
    assert diagnose(fixed) == []
