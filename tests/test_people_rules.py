"""特定の人を入れる・入れない決まり(H9)。名前はすべて架空。"""

import random
from collections import Counter
from itertools import product

import pytest
import yaml

from seeft_diagnose.diagnose import diagnose
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.people_rules import PeopleRules, missing_slots
from seeft_eval.report import evaluate
from seeft_export.review import find_problems
from seeft_method_b.declarations import DeclarationError, parse_declarations
from seeft_method_b.run import default_declarations, generate_shift
from seeft_normalize.schema import Assignment, Constraint
from seeft_repair.solver import repair
from seeft_rules.people import RuleError, apply_rules, draft, main, read_rules
from seeft_synth.generate import generate
from test_diagnose import SLOTS, make_schema
from test_method_b import assert_matches_a_recount, search_of
from test_review import put


def rule(cid, bound, *people, task=None, hardness="hard", **kw):
    params = {"people": list(people), "bound": bound, **({"task_id": task} if task else {}), **kw}
    return Constraint(constraint_id=cid, type="person", hardness=hardness, params=params)


def with_rules(schema, *rules):
    return schema.model_copy(update={"constraints": list(rules)})


def person_violations(schema, shift):
    return [v for v in run_hard_checks(schema, shift).violations if v.type == "person"]


def jobs(shift, i=0):
    return {a.person_id: a.task_id for a in shift if a.slot_id == SLOTS[i] and a.task_id}


# ---- 採点 ---------------------------------------------------------------------

DAY = dict(task_id="T", level=1, start_time="06:00", end_time="07:00", min_staff=0)


@pytest.mark.parametrize("rules, work, found", [
    ([rule("a", "all", "A", task="T")], put("A", "T", 0, 1, 2, 3), 0),
    ([rule("a", "all", "A", task="T")], put("A", "T", 0, 1), 1),                       # 人 × 決まりで1件
    ([rule("a", "all", "A", task="T", leave=2)], put("A", "T", 0, 1), 0),
    ([rule("a", "all", "A", task="T", leave=1)], put("A", "T", 0, 1), 1),
    ([rule("a", "all", "A", "B", task="T")], put("X", "T", 0), 2),
    ([rule("a", "all", "A", task="T", start="06:30")], put("A", "T", 2, 3), 0),
    ([rule("a", "any", "A", "B", task="T")], put("A", "T", 0, 1) + put("B", "T", 2), 1),  # 1コマ空いた
    ([rule("a", "none", "A", task="T")], put("A", "T", 0, 1), 2),
    ([rule("a", "none", "A", task="T")], put("A", "U", 0, 1), 0),
    ([rule("a", "none", "A", start="06:15")], put("A", "U", 0, 1), 1),                 # 業務を書かなければ全部
    ([rule("a", "all", "A", task="T", hardness="soft")], [], 0),
])
def test_violations(rules, work, found):
    s = with_rules(make_schema(DAY, DAY | {"task_id": "U"}), *rules)
    assert len(person_violations(s, work)) == found
    assert len(run_hard_checks(s, work).unmet_wishes) == (rules[0].hardness == "soft")


def test_absence_and_meals_are_not_violations():
    s = with_rules(make_schema(DAY, dict(task_id="M", name="朝 食事", start_time="06:00", end_time="07:00"),
                               away={("A", 0)}),
                   rule("a", "all", "A", task="T"), rule("b", "any", "A", task="T"))
    assert not person_violations(s, put("A", "M", 1, 2) + put("A", "T", 3))


def test_named_for_a_short_task_during_a_long_one():
    """長い業務の途中で、別の業務にも指名されていれば、その間はいなくてよい。"""
    s = with_rules(make_schema(DAY, DAY | {"task_id": "U", "end_time": "06:30"}),
                   rule("long", "all", "A", task="T", leave=1), rule("short", "all", "A", task="U"))
    assert not person_violations(s, put("A", "U", 0, 1) + put("A", "T", 2))
    assert [v.constraint_id for v in person_violations(s, put("A", "T", 0, 1, 2, 3))] == ["short"]


def test_named_person_may_join_the_owner_only_task():
    s = make_schema(dict(task_id="T"))  # 総務局だけの業務。X は企画局
    assert run_hard_checks(s, put("X", "T", 0)).counts["level_fit"] == 1
    named = with_rules(s, rule("a", "any", "X", "A", task="T"))
    assert run_hard_checks(named, put("X", "T", 0)).counts["level_fit"] == 0


def test_task_that_is_not_held_has_no_rule():
    s = with_rules(make_schema(DAY | {"max_staff": 0, "opt_staff": 0}), rule("a", "all", "A", task="T"))
    assert not person_violations(s, [])


# ---- シフト作成 ---------------------------------------------------------------

def random_day(seed):
    """1コマ・4人・3業務と、でたらめな決まり。"""
    rng = random.Random(seed)
    tasks = []
    for t in "TUV":
        low = rng.randint(0, 2)
        tasks.append(dict(task_id=t, level=rng.randint(1, 3), min_staff=low, opt_staff=low, end_time="06:15",
                          max_staff=max(1, low + rng.randint(0, 1)), owner_bureau=rng.choice(["総務局", "企画局"])))
    s = make_schema(*tasks, away={(rng.choice("ABCX"), 0)} if rng.random() < .3 else ())
    rules = []
    for i in range(rng.randint(1, 3)):
        bound = rng.choice(["all", "any", "none"])
        people = rng.sample("ABCX", {"all": 1, "any": 2, "none": 1}[bound])
        rules.append(rule(f"r{i}", bound, *people, task=rng.choice("TUV"),
                          hardness="soft" if bound != "none" and rng.random() < .2 else "hard"))
    return with_rules(s, *rules), rng


@pytest.mark.parametrize("seed", range(120))
def test_best_arrangement_is_found(seed):
    """全部の置き方を試しても、守れない決まり → 人数の大きな不足 → 不足 の順で、これより良いものはない。"""
    s, _ = random_day(seed)
    absent = {v.person_id for v in s.availability if not v.available and v.slot_id == SLOTS[0]}

    def score(shift):
        r = run_hard_checks(s, shift)
        c = r.counts
        if c["availability"] or c["staff_max"] or c["level_fit"]:
            return None
        if any(v.type == "person" and v.cells and len(v.cells) == 1 and v.slot_id for v in r.violations):
            return None  # 入れない決まりは、必ず守る
        lack = sum(max(0, t.min_staff - sum(a.task_id == t.task_id for a in shift)) for t in s.tasks)
        return c["person"], *r.far_short, c["staff_min"], lack, len(r.unmet_wishes)

    options = [[None] if p in absent else [None, "T", "U", "V"] for p in "ABCX"]
    best = min(x for ts in product(*options)
               if (x := score([a for p, t in zip("ABCX", ts) if t for a in put(p, t, 0)])))
    shift, plan = generate_shift(s, steps=300)
    assert score([a for a in shift if a.task_id]) == best


def test_undecided_task_gets_only_the_named_person():
    s = make_schema(dict(task_id="T", level=1, min_staff=None, opt_staff=None, max_staff=None))
    assert not any(a.task_id for a in generate_shift(s, steps=2000)[0])
    shift, _ = generate_shift(with_rules(s, rule("a", "all", "B", task="T")), steps=2000)
    assert jobs(shift) == jobs(shift, 1) == {"B": "T"}


def busy_day(seed=0):
    """300人規模の1日に、いろいろな決まりを足す。"""
    s, rng = generate(seed), random.Random(seed)
    free = Counter(v.person_id for v in s.availability if v.available)
    people = [p for p in sorted(free) if free[p] == len(s.slots)]
    rng.shuffle(people)
    tasks = [t for t in s.tasks if not s.is_meal(t) and t.name not in s.status_words and t.min_staff and t.max_staff > 1]
    ctx = EvalContext(s, [])
    rules, pick = [], iter(people)
    for i, t in enumerate(rng.sample(tasks, 24)):
        n = len(ctx.active_slots(t))
        if i % 3 == 0:
            rules.append(rule(f"r{i}", "any", next(pick), next(pick), task=t.task_id))
        elif i % 3 == 1:
            rules.append(rule(f"r{i}", "all", next(pick), task=t.task_id, leave=8 if n > 16 else 0))
        else:
            rules.append(rule(f"r{i}", "none", next(pick), next(pick), next(pick), task=t.task_id))
    rules.append(rule("late", "none", next(pick), next(pick), start="18:00"))
    return with_rules(s, *rules)


@pytest.mark.parametrize("seed", range(2))
def test_a_full_day_keeps_every_rule(seed):
    s = busy_day(seed)
    bare = s.model_copy(update={"constraints": []})
    assert person_violations(s, generate_shift(bare, steps=0)[0])  # 決まりを知らせなければ、守れない
    search = search_of(s, steps=80_000)
    assert_matches_a_recount(search)
    r = evaluate(s, search.assignments())
    assert r.hard.total == 0
    assert r.soft.score > evaluate(s, generate_shift(s, steps=0)[0]).soft.score + 5  # 決まりがあっても良くなる


def test_long_task_leaves_time_to_rest():
    s = make_schema(dict(task_id="T", level=1, start_time="06:00", end_time="18:00", max_staff=1, opt_staff=1, min_staff=0))
    s = with_rules(s, rule("a", "all", "A", task="T", leave=8))
    shift, _ = generate_shift(s, steps=30_000)
    a = PeopleRules.of(EvalContext(s, []), s.constraints).always[0]
    away = [SLOTS.index(x) for x in missing_slots(a, EvalContext(s, shift))]
    assert len(away) == 8 and away[-1] - away[0] > 7  # 離れてよい2時間を、分けて使い切る


def test_no_rules_change_nothing():
    s = generate(1)
    assert generate_shift(s, steps=20_000)[0] == generate_shift(with_rules(s), steps=20_000)[0]


def test_wrong_declarations_are_reported():
    s = make_schema(DAY)
    with pytest.raises(DeclarationError) as e:
        parse_declarations([rule("a", "all", "Z", task="T"), rule("b", "all", "A"), rule("c", "any", "A", task="Q"),
                            rule("d", "none", "A", leave=3)], s)
    text = "\n".join(e.value.errors)
    assert all(x in text for x in ["「Z」は名簿にない", "task_id を省略", "「Q」は対象のタスクにない", "leave を書ける"])
    assert len(parse_declarations(default_declarations(with_rules(s, rule("a", "all", "A", task="T"))), s))


# ---- 組み直し -----------------------------------------------------------------

def edit(before, *cells):
    now = {(a.person_id, a.slot_id): a for a in before}
    for pid, i, t in cells:
        now[pid, SLOTS[i]] = Assignment(person_id=pid, slot_id=SLOTS[i], task_id=t,
                                        status="assigned" if t else "unassigned")
    return list(now.values()), {(p, SLOTS[i]) for p, i, _ in cells}


ONE = dict(level=1, end_time="06:15", max_staff=1)


def test_repair_does_not_move_the_named_person():
    s = make_schema(ONE | dict(task_id="T"), ONE | dict(task_id="U"), away={("X", 0)})
    before = put("A", "T", 0) + put("B", "U", 0)
    edited, pins = edit(before, ("A", 0, None))
    away = [v for v in s.availability]
    for v in away:  # 空いている C も使えなくして、代わりを B だけにする
        if v.person_id == "C":
            v.available = False
    assert jobs(repair(s, before, edited, pins).shift) in ({"B": "U"}, {"B": "T"})
    s = with_rules(s, rule("a", "all", "B", task="U"))
    assert jobs(repair(s, before, edited, pins).shift) == {"B": "U"}


def test_repair_brings_in_another_named_person():
    s = with_rules(make_schema(ONE | dict(task_id="T")), rule("a", "any", "A", "C", task="T"))
    before = put("A", "T", 0)
    edited, pins = edit(before, ("A", 0, None))
    r = repair(s, before, edited, pins)
    assert jobs(r.shift) == {"C": "T"} and not find_problems(s, r.shift).keys() & {("person", "a", 0, None)}


def test_repair_keeps_the_only_person_of_an_any_rule():
    s = with_rules(make_schema(ONE | dict(task_id="T")), rule("a", "any", "B", task="T"))
    before = put("B", "T", 0)
    edited, pins = edit(before, ("C", 0, "T"))  # 最大1名を超えた。B は外せない
    assert jobs(repair(s, before, edited, pins).shift) == {"B": "T", "C": "T"}


def test_repair_does_not_use_a_banned_person():
    s = with_rules(make_schema(ONE | dict(task_id="T")), rule("a", "none", "B", task="T"), rule("b", "none", "C"))
    before = put("A", "T", 0)
    edited, pins = edit(before, ("A", 0, None))
    assert jobs(repair(s, before, edited, pins).shift) == {"X": "T"}


@pytest.mark.parametrize("seed", range(120))
def test_repair_never_breaks_more_rules(seed):
    s, rng = random_day(seed)
    before = [a for a in generate_shift(s, steps=0)[0] if a.task_id]
    edited, pins = edit(before, (rng.choice("ABCX"), 0, rng.choice([None, "T", "U", "V"])))
    broken = lambda shift: {v.constraint_id for v in person_violations(s, shift)}
    r = repair(s, before, edited, pins)
    assert r.proven and broken(r.shift) <= broken(edited) | broken(before)


# ---- 診断 ---------------------------------------------------------------------

def test_rules_that_cannot_be_kept_are_asked():
    s = with_rules(make_schema(DAY | dict(max_staff=1), DAY | dict(task_id="U", name="受付"), dict(task_id="L"),
                               away={("B", 0), ("C", 0), ("C", 1), ("C", 2), ("C", 3)}),
                   rule("1", "all", "A", "B", task="T"), rule("2", "all", "A", task="U"), rule("3", "all", "C", task="U"),
                   rule("4", "none", "A", task="U"), rule("5", "any", "X", task="L"))
    found = {f.task_ids[0]: "。".join(f.facts) for f in diagnose(s) if f.kind == "people"}
    assert "「受付」にも入る決まり" in found["T"] and "最大1名に対し、入れる決まりの人が2名" in found["T"]
    assert "B(総務局)を入れる決まりだが、06:00〜06:15は不在" in found["T"]
    assert "一度も入れない" in found["U"] and "入れない決まりの両方" in found["U"]
    assert "例外として入れる" in found["L"]
    assert not [f for f in diagnose(make_schema(DAY)) if f.kind == "people"]


def test_named_outsider_is_not_counted_as_a_shortage():
    s = make_schema(dict(task_id="T", min_staff=4))  # 総務局は3人
    assert any(f.kind == "contradiction" for f in diagnose(s))
    assert not any(f.kind == "contradiction" for f in diagnose(with_rules(s, rule("a", "all", "X", task="T"))))


# ---- ファイル -----------------------------------------------------------------

@pytest.fixture
def world():
    s = make_schema(DAY | dict(name="受付", remark_raw="架空花子、田中さん"), DAY | dict(task_id="U", name="警備", end_time="18:00"),
                    DAY | dict(task_id="V", name="搬入"), DAY | dict(task_id="W", name="搬入", start_time="06:30"),
                    dict(task_id="M", name="朝 食事"))
    for p, n in zip(s.people, ["架空 花子", "田中 一", "田中 二", "見本 太郎"]):
        p.name = n
    return s


def read(text, s):
    return read_rules(yaml.safe_load(text), s)


def test_file_is_read(world):
    got = read("""
- {業務: 受付, 入れる: [架空花子, 田中　一], 元の文: "2人で"}
- {業務: 警備, 入れる: 見本 太郎}
- {業務: 警備, 入れる: 見本 太郎, 離れてよい: 0}
- {業務: W, だれか入れる: [田中 一, 田中 二], 開始: 6:45, できれば: true}
- {入れない: [架空 花子], 開始: 20:00}
""", world)
    assert [(c.params["bound"], c.params["people"], c.params.get("task_id"), c.params["leave"], c.hardness.value) for c in got] == [
        ("all", ["A", "B"], "T", 0, "hard"), ("all", ["X"], "U", 8, "hard"), ("all", ["X"], "U", 0, "hard"),
        ("any", ["B", "C"], "W", 0, "soft"), ("none", ["A"], None, 0, "hard")]
    assert (got[3].params["start"], got[4].params["start"], got[0].raw_text) == ("06:45", "20:00", "2人で")
    twice = apply_rules(apply_rules(world, got), got[:2])
    assert len(twice.constraints) == 2


@pytest.mark.parametrize("text, message", [
    ("- {業務: 受付, 入れる: [架空 花代]}", "名簿にない名前「架空 花代」。「架空花子」のことか"),
    ("- {業務: 受け付け, 入れる: [架空 花子]}", "この日にない業務"),
    ("- {業務: 搬入, 入れる: [架空 花子]}", "V(06:00〜07:00)、W(06:30〜07:00)"),
    ("- {業務: 受付}", "どれか1つを書く"),
    ("- {業務: 受付, 入れる: [架空 花子], 入れない: [田中 一]}", "どれか1つを書く"),
    ("- {入れる: [架空 花子]}", "「業務」を書く"),
    ("- {業務: 受付, 入れる: []}", "人の名前がない"),
    ("- {業務: 受付, 入れる: [架空 花子], 開始: 朝}", "15分刻みの時刻でない"),
    ("- {業務: 受付, 入れる: [架空 花子], 開始: '12:00'}", "当てはまるコマがない"),
    ("- {業務: 受付, 入れる: [架空 花子], 離れてよい: 20}", "15分刻みの分"),
    ("- {業務: 受付, だれか入れる: [架空 花子], 離れてよい: 30}", "bound が all のときだけ"),
    ("- {業務: 受付, 入れる: [架空 花子], 元の分: あ}", "知らない項目「元の分」。「元の文」のことか"),
    ("- {業務: 朝 食事, 入れる: [架空 花子]}", "食事なので"),
    ("業務: 受付", "一覧で書く"),
])
def test_mistakes_in_the_file_are_reported(world, text, message):
    with pytest.raises(RuleError) as e:
        read(text, world)
    assert message in "\n".join(e.value.errors)


def test_draft_takes_names_from_the_remarks(world):
    items, asks = draft(world)
    assert items == [{"業務": "受付", "入れる": ["架空 花子"], "元の文": "架空花子、田中さん"}]
    assert asks == ["受付(T): 「田中」は誰か(田中 一、田中 二)"]


def test_commands(world, tmp_path, monkeypatch, capsys):
    src, rules, out = tmp_path / "s.json", tmp_path / "r.local.yaml", tmp_path / "o.json"
    src.write_text(world.model_dump_json(), encoding="utf-8")
    run = lambda *args: (monkeypatch.setattr("sys.argv", ["x", *map(str, args)]), main())
    run(src, "--draft", rules)
    assert "「田中」は誰か" in rules.read_text(encoding="utf-8")
    with pytest.raises(SystemExit):  # 直した下書きを上書きしない
        run(src, "--draft", rules)
    run(src, rules, "--out", out)
    assert "受付: 架空 花子を入れる" in capsys.readouterr().out
    assert len(type(world).model_validate_json(out.read_text(encoding="utf-8")).constraints) == 1
