"""どんな人を入れるかの決まり(H10)。部門・役職・車など。名前はすべて架空。"""

import random
from itertools import product

import pytest
import yaml
from ortools.sat.python import cp_model

from seeft_diagnose.diagnose import diagnose
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.member_rules import matches
from seeft_eval.report import evaluate
from seeft_export.review import find_problems
from seeft_method_b.compiler import plan_headcount
from seeft_method_b.declarations import DeclarationError, parse_declarations
from seeft_method_b.run import default_declarations, generate_shift
from seeft_normalize.schema import Constraint, Person
from seeft_repair.solver import repair
from seeft_rules.people import RuleError, apply_rules, describe_rule, draft, read_rules
from seeft_synth.generate import generate
from test_diagnose import SLOTS, make_schema
from test_method_b import assert_matches_a_recount, search_of
from test_people_rules import edit, jobs, rule, with_rules
from test_review import put


def member(cid, bound, who, n=None, task="T", hardness="hard", **kw):
    params = {"task_id": task, "who": who.split(), "bound": bound, **({"n": n} if n else {}), **kw}
    return Constraint(constraint_id=cid, type="member", hardness=hardness, params=params)


def crew(*tasks, away=(), **has):
    """has は 条件 → 当てはまる人(A・B・C は総務局、X は企画局)。"""
    s = make_schema(*tasks, away=away)
    for p in s.people:
        p.has_car = p.person_id in has.get("car", "")
        p.is_rookie = p.person_id in has.get("rookie", "")
        p.affiliations = ["国際団体"] if p.person_id in has.get("dept", "") else []
    return s


def found(schema, shift):
    return [v for v in run_hard_checks(schema, shift).violations if v.type == "member"]


# ---- 条件 ---------------------------------------------------------------------

@pytest.mark.parametrize("who, person, ok", [
    ("car", dict(has_car=True), True), ("car", dict(has_car=None), False),
    ("tent", dict(tent_skill="can_if_directed"), True), ("tent", dict(tent_skill="cannot"), False),
    ("dept:国際団体部門", dict(affiliations=["国際団体"]), True), ("dept:国際団体", dict(affiliations=["国際団体部門"]), True),
    ("dept:music nuts", dict(affiliations=["MUSIC", "NUTs"], dept_raw="MUSIC　NUTs、広報"), True),
    ("dept:広報", dict(affiliations=["校外広報"]), False),
    ("role:局長", dict(role=["副局長"]), False), ("role:局長", dict(role=["局長"]), True),
    ("grade:M1", dict(grade="M1"), True), ("gender:女性", dict(gender="female"), True), ("gender:女性", {}, False),
    ("bureau:情報局", dict(bureau="渉外局, 情報局"), True), ("bureau:他局", {}, True),
    ("bureau:他局", dict(bureau="総務局, 企画局"), False),
])
def test_who(who, person, ok):
    p = Person(**{"person_id": "A", "name": "架空", "bureau": "企画局", **person})
    assert matches(p, [who], "総務局") == ok


# ---- 採点 ---------------------------------------------------------------------

DAY = dict(task_id="T", level=1, start_time="06:00", end_time="07:00", min_staff=0)
ALL_DAY = [i for i in range(4)]


@pytest.mark.parametrize("r, work, n", [
    (member("a", "min", "car", 1), put("A", "T", 0, 1, 2) + put("C", "T", 3), 1),   # 決まり × コマ
    (member("a", "min", "car", 2), put("A", "T", *ALL_DAY) + put("B", "T", *ALL_DAY), 0),
    (member("a", "min", "car", 1, start="06:30"), put("A", "T", 2, 3), 0),
    (member("a", "max", "car", 1), put("A", "T", 0, 1) + put("B", "T", 1), 1),
    (member("a", "exact", "car", 1), put("A", "T", 0, 1) + put("B", "T", 1, 2), 2),
    (member("a", "all", "car"), put("A", "T", 0) + put("C", "T", 0, 1) + put("X", "T", 0), 3),  # 人 × コマ
    (member("a", "all", "car rookie"), put("C", "T", 0), 0),                          # どれかに当てはまればよい
    (member("a", "none", "car"), put("A", "T", 0) + put("C", "T", 0), 1),
    (member("a", "all", "car", hardness="soft"), put("C", "T", 0), 0),
])
def test_violations(r, work, n):
    s = with_rules(crew(DAY, car="AB", rookie="C"), r)
    assert len(found(s, work)) == n
    assert len(run_hard_checks(s, work).unmet_wishes) == (r.hardness == "soft")


def test_named_person_is_an_exception():
    s = with_rules(crew(DAY, car="A"), member("a", "all", "car"), rule("b", "all", "C", task="T"))
    assert not found(s, put("C", "T", 0)) and found(s, put("B", "T", 0))


def test_only_the_department_may_come_from_another_bureau():
    """担当局だけの業務でも、所属で「だけ」と決めた人は入れる。車の有無で決めたときは、担当局の人から選ぶ。"""
    s = crew(dict(task_id="T"), dept="AX", car="AX")
    level = lambda *r: run_hard_checks(with_rules(s, *r), put("X", "T", 0)).counts["level_fit"]
    assert [level(), level(member("a", "all", "dept:国際団体")), level(member("a", "all", "car")),
            level(member("a", "min", "dept:国際団体", 1))] == [1, 0, 1, 1]


@pytest.mark.parametrize("bound, n, who, guests, broken", [
    ("max", 1, "bureau:他局", 1, 0), ("exact", 1, "bureau:企画局", 1, 0), ("max", 1, "bureau:他局", 2, 4),
    ("min", 1, "bureau:企画局", 1, 4),   # 上限がないので、担当局だけの業務の例外にはしない
    ("max", 1, "dept:国際団体", 1, 4)])  # 部門の「まで」は上限を決めただけで、頼んではいない
def test_as_many_guests_as_written_may_enter_an_owner_only_task(bound, n, who, guests, broken):
    s = with_rules(crew(DAY | dict(level=3), dept="XY"), member("a", bound, who, n))
    s.people.append(Person(person_id="Y", name="Y", bureau="企画局", affiliations=["国際団体"]))
    work = put("A", "T", *ALL_DAY) + [x for p in "XY"[:guests] for x in put(p, "T", *ALL_DAY)]
    assert len([v for v in run_hard_checks(s, work).violations if v.type != "availability"]) == broken


def test_guests_are_borrowed_only_up_to_the_written_number():
    """最低3人の担当局だけの業務に、担当局は2人。他局から1人だけ借りる。"""
    s = with_rules(crew(DAY | dict(level=3, min_staff=3, max_staff=4), away={("C", i) for i in ALL_DAY}),
                   member("a", "max", "bureau:他局", 1))
    s.people.append(Person(person_id="Y", name="Y", bureau="企画局"))
    shift, plan = generate_shift(s, steps=2000)
    there = [{a.person_id for a in shift if a.task_id == "T" and a.slot_id == SLOTS[i]} for i in ALL_DAY]
    assert plan.shortages == 0 and all({"A", "B"} < x and len(x) == 3 for x in there)


def test_the_only_qualified_person_may_eat():
    meal = dict(task_id="M", name="朝 食事", start_time="06:00", end_time="07:00")
    work = put("A", "M", 0, 1) + put("A", "T", 2, 3)
    assert not found(with_rules(crew(DAY, meal, car="A"), member("a", "min", "car", 1)), work)
    assert len(found(with_rules(crew(DAY, meal, car="AB"), member("a", "min", "car", 1)), work)) == 2


def test_task_without_a_headcount_is_not_checked():
    s = with_rules(crew(DAY | dict(min_staff=None, opt_staff=None, max_staff=None), car="A"), member("a", "min", "car", 1))
    assert not found(s, []) and not any(a.task_id for a in generate_shift(s, steps=100)[0])


# ---- シフト作成 ---------------------------------------------------------------

def random_day(seed):
    """1コマ・4人・3業務と、でたらめな決まり。5000番からは、局の人数の決まりも混ぜる。"""
    kinds = ["car", "rookie", "dept:国際団体", "car dept:国際団体"] + ["bureau:他局", "bureau:企画局"] * 2 * (seed >= 5000)
    rng = random.Random(seed)
    tasks = []
    for t in "TUV":
        low = rng.randint(0, 2)
        tasks.append(dict(task_id=t, level=rng.randint(1, 3), min_staff=low, opt_staff=low, end_time="06:15",
                          max_staff=max(1, low + rng.randint(0, 1)), owner_bureau=rng.choice(["総務局", "企画局"])))
    some = lambda: rng.sample("ABCX", rng.randint(1, 3))
    s = crew(*tasks, away={(rng.choice("ABCX"), 0)} if rng.random() < .3 else (), car=some(), rookie=some(), dept=some())
    rules = []
    for i in range(rng.randint(1, 3)):
        bound = rng.choice(["all", "none", "min", "min", "max", "exact"])
        rules.append(member(f"r{i}", bound, rng.choice(kinds),
                            rng.randint(1, 2) if bound in ("min", "max", "exact") else None,
                            task=rng.choice("TUV"), hardness="soft" if rng.random() < .25 else "hard"))
    if rng.random() < .4:
        rules.append(rule("named", rng.choice(["all", "any"]), rng.choice("ABCX"), task=rng.choice("TUV")))
    return with_rules(s, *rules), rng


@pytest.mark.parametrize("seed", [*range(120), 1230, 1300, 1927, 1949, *range(5000, 5080)])
def test_best_arrangement_is_found(seed):
    """全部の置き方を試しても、守れない指名 → ほかの決まり → 人数の大きな不足 → 不足 の順で、これより良いものはない。"""
    s, _ = random_day(seed)
    absent = {v.person_id for v in s.availability if not v.available and v.slot_id == SLOTS[0]}
    rules = {c.constraint_id: c.params for c in s.constraints}

    def score(shift):
        r = run_hard_checks(s, shift)
        if r.counts["availability"] or r.counts["staff_max"] or r.counts["level_fit"]:
            return None
        named = broken = lack = wishes = 0
        for v in r.violations + r.unmet_wishes:
            soft = v in r.unmet_wishes
            p = rules.get(v.constraint_id, {})
            if v.type == "member" and p["bound"] in ("min", "exact") and len(v.cells) < p["n"]:
                off = p["n"] - len(v.cells)
                broken, lack, wishes = broken + (not soft), lack + off * (not soft), wishes + off * soft
            elif v.type == "member":
                if not soft:
                    return None  # 上限と、入れない人は、必ず守る
                wishes += len(v.cells) - p.get("n", 0)
            elif v.type == "person":
                named += 1
        lack += sum(max(0, t.min_staff - sum(a.task_id == t.task_id for a in shift)) for t in s.tasks)
        return named, broken, *r.far_short, r.counts["staff_min"], lack, wishes

    options = [[None] if p in absent else [None, "T", "U", "V"] for p in "ABCX"]
    best = min(x for ts in product(*options)
               if (x := score([a for p, t in zip("ABCX", ts) if t for a in put(p, t, 0)])))
    shift, _ = generate_shift(s, steps=300)
    assert score([a for a in shift if a.task_id]) == best


@pytest.mark.parametrize("nth", range(2, 9))
def test_running_out_of_time_falls_back_to_the_last_solution(monkeypatch, nth):
    """nth 回目の計算だけが時間切れになる。空の解を読むと、プロセスごと落ちることがあった。"""
    calls = []

    class Solver(cp_model.CpSolver):
        def solve(self, model, *args):
            calls.append(self)
            if len(calls) == nth:
                self.parameters.max_deterministic_time = 0
            self.status = super().solve(model, *args)
            assert (self.status == cp_model.UNKNOWN) == (len(calls) == nth)
            return self.status

        def value(self, x):
            assert self.status != cp_model.UNKNOWN, "空の解を読んだ"
            return super().value(x)

        boolean_value = value

    monkeypatch.setattr(cp_model, "CpSolver", Solver)
    # 決まりも人数も守りきれず、「できれば」もある1コマ。どの段階の計算も行われる
    s = with_rules(crew(DAY | dict(min_staff=5, max_staff=9, end_time="06:15"),
                        DAY | dict(task_id="U", min_staff=4, end_time="06:15"), car="A"),
                   member("a", "min", "car", 2), member("b", "min", "car", 1, task="U", hardness="soft"))
    plan = plan_headcount(s, default_declarations(s))
    assert len(calls) >= nth
    placed = {t: sum(plan.counts[t, SLOTS[0]].values()) for t in "TU"}
    assert plan.shortages == (placed["T"] < 5) + (placed["U"] < 4) and sum(placed.values()) <= 4


def busy_day(seed=0):
    """300人規模の1日に、いろいろな決まりを足す。"""
    s, rng = generate(seed), random.Random(seed)
    for p in s.people:
        p.has_car, p.health_check, p.is_rookie = rng.random() < .4, rng.random() < .35, rng.random() < .4
    ctx = EvalContext(s, [])
    tasks = [t for t in s.tasks if not s.is_meal(t) and t.name not in s.status_words
             and t.min_staff and 1 < t.max_staff < 12 and len(ctx.active_slots(t)) <= 12]
    kinds = [("min", "car", 1), ("all", "health_check", None), ("max", "rookie", 2), ("none", "rookie", None)]
    return with_rules(s, *(member(f"r{i}", b, w, n, task=t.task_id)
                           for i, (t, (b, w, n)) in enumerate(zip(rng.sample(tasks, 16), kinds * 4))))


@pytest.mark.parametrize("seed", range(2))
def test_a_full_day_keeps_every_rule(seed):
    s = busy_day(seed)
    bare = s.model_copy(update={"constraints": []})
    assert found(s, generate_shift(bare, steps=0)[0])  # 決まりを知らせなければ、守れない
    search = search_of(s, steps=80_000)
    assert_matches_a_recount(search)
    for (t, i), quotas in search.quotas.items():
        assert all(n == sum(search.rows[p][i] == t for p in people) for people, _, _, n in quotas)
    r = evaluate(s, search.assignments())
    assert r.hard.total == 0
    assert r.soft.score > evaluate(s, generate_shift(s, steps=0)[0]).soft.score + 5


def test_wrong_declarations_are_reported():
    with pytest.raises(DeclarationError) as e:
        parse_declarations([member("a", "min", "car"), member("b", "all", "car", 2), member("c", "all", "dept:広報"),
                            member("d", "all", "car", task="Q")], crew(DAY))
    text = "\n".join(e.value.errors)
    assert all(x in text for x in ["ほかでは書く", "書かず", "「dept:広報」は使えない", "「Q」は対象のタスクにない"])


# ---- 組み直し -----------------------------------------------------------------

ONE = dict(level=1, end_time="06:15")


def test_repair_brings_in_another_qualified_person():
    s = with_rules(crew(ONE | dict(task_id="T", max_staff=1), car="AC"), member("a", "min", "car", 1))
    before = put("A", "T", 0)
    edited, pins = edit(before, ("A", 0, None))
    assert "車を出せる人を1人以上にする決まりに対して0人" in find_problems(s, edited)["member", "a", 0, None].detail
    r = repair(s, before, edited, pins)
    assert jobs(r.shift) == {"C": "T"} and r.proven


@pytest.mark.parametrize("seed", [*range(120), 138, 1103, 1767])
def test_repair_never_breaks_more_rules(seed):
    s, rng = random_day(seed)
    before = [a for a in generate_shift(s, steps=0)[0] if a.task_id]
    edited, pins = edit(before, (rng.choice("ABCX"), 0, rng.choice([None, "T", "U", "V"])))
    broken = lambda shift: {k for k in find_problems(s, shift) if k[0] in ("member", "person", "level_fit")}
    r = repair(s, before, edited, pins)
    assert r.proven and broken(r.shift) <= broken(edited) | broken(before)


# ---- 診断 ---------------------------------------------------------------------

def facts(s):
    return {f.task_ids[0]: "。".join(f.facts) for f in diagnose(s) if f.kind == "people"}


def test_rules_that_cannot_be_kept_are_asked():
    s = with_rules(crew(DAY | dict(min_staff=2), DAY | dict(task_id="U", max_staff=1), dict(task_id="L"),
                        DAY | dict(task_id="W", end_time="12:00"), away={("A", 0)}, car="A", rookie="AB", dept="AX"),
                   member("1", "all", "car"), member("2", "min", "rookie", 2, task="U"),
                   member("3", "all", "dept:国際団体", task="L"), member("4", "min", "car", 1, task="W", start="06:30"))
    got = facts(s)
    assert "車を出せる人だけにする決まりで、最低2名だが、入れるのは最少0人(06:00〜07:00)" in got["T"]
    assert "入れるのは最少1人(06:00〜06:15)" in got["U"] and "最大1名に対し" in got["U"]
    assert "ほかの局の人が1人いる。例外として入れる" in got["L"]
    assert "ちょうど1人しかいない(06:30〜12:00)" in got["W"]
    assert "空欄で" not in got["T"]
    for p in s.people[1:]:
        p.has_car = None
    assert "当てはまるか分からない人が3人いる" in facts(s)["T"]
    clash = facts(with_rules(crew(DAY, DAY | dict(task_id="U", name="受付"), car="A"), member("a", "min", "car", 1),
                             rule("b", "all", "A", task="U")))
    assert "A(総務局)は、同じ時間に「受付」に指名されている" in clash["T"]
    assert not facts(with_rules(crew(DAY, car="AB"), member("a", "min", "car", 1)))


# ---- ファイル -----------------------------------------------------------------

@pytest.fixture
def world():
    def task(tid, name, remark, **kw):
        return DAY | dict(task_id=tid, name=name, remark_raw=remark, min_staff=1, max_staff=3) | kw
    s = crew(task("T1", "氷購入", "車必須"), task("T2", "国際閉店チェック", "国際団体部門員で構成"),
             task("T3", "朝ご飯", "国際団体部門員2人はほしい(できたらB4)"), task("T4", "国際団体片付け", "部門員のみ"),
             task("T5", "撮影", "SNS部門担当"), task("T6", "見送り", "局長タスク"), task("T7", "設営", "他局員：4人"),
             task("T8", "旗", "A+新入生1人"), task("T9", "洗濯", "M1M2に任せたい"),
             task("TA", "案内", None, detail_raw="国団部門で構成"), task("TB", "見回り", "黄色い服", detail_raw="国団部門を優先的に投入"),
             task("TC", "撤収", "団体部門で構成"), task("TD", "誘導", "企画局員2人、田中"),
             task("TE", "運営", "企画局員2名", level=3), task("TF", "台本", "ボイッサーが、他局の人"),
             task("TG", "受付", "企画局員数名"), car="A", rookie="B", dept="ABX")
    s.people[3].role = ["局長"]
    return s


def test_file_is_read(world):
    got = read_rules(yaml.safe_load("""
- {業務: 氷購入, どんな人: 車を出せる人, 何人: 1人以上}
- {業務: 見送り, どんな人: [局長, 部門長, 国際団体部門員], 何人: だけ, 開始: "6:30"}
- {業務: 旗, どんな人: 新入生, 何人: ちょうど2名, できれば: true}
- {業務: 旗, どんな人: 企画局, 何人: 入れない}
- {業務: 旗, 入れる: A}
"""), world)
    keys = lambda c: {k: c.params[k] for k in ("who", "bound", "n", "start") if k in c.params}
    assert [keys(c) for c in got[:4]] == [
        dict(who=["car"], bound="min", n=1), dict(who=["role:局長", "role:部門長", "dept:国際団体"], bound="all", start="06:30"),
        dict(who=["rookie"], bound="exact", n=2), dict(who=["bureau:企画局"], bound="none")]
    assert [(c.type, c.constraint_id, c.hardness.value) for c in got[2:]] == [
        ("member", "H10:3", "soft"), ("member", "H10:4", "hard"), ("person", "H9:5", "hard")]
    twice = apply_rules(apply_rules(world, got), got[:2])
    assert len(twice.constraints) == 2 and parse_declarations(default_declarations(twice), twice)
    assert describe_rule(got[1], world) == "見送り 06:30〜終わり: 局長の人か部門長の人か国際団体部門の人: だけ(名簿に3人)"


@pytest.mark.parametrize("text, message", [
    ("{業務: 氷購入, どんな人: 車を出せる人, 何人: 2人}", "「何人」は、「だけ」「1人以上」"),
    ("{業務: 氷購入, どんな人: 車を出せる人}", "空欄"),
    ("{業務: 氷購入, 何人: だけ}", "「どんな人」がない"),
    ("{業務: 氷購入, どんな人: SNS部門, 何人: だけ}", "名簿に1人もいない部門「SNS部門」"),
    ("{業務: 氷購入, どんな人: 国際団隊部門, 何人: だけ}", "。「国際団体部門」「国際団体」のことか"),
    ("{業務: 氷購入, どんな人: 委員長, 何人: 1人以上}", "当てはまる人が、名簿に1人もいない"),
    ("{業務: 氷購入, どんな人: 新入生, 何人: だけ, 入れる: A}", "どれか1つを書く"),
    ("{どんな人: 新入生, 何人: だけ}", "「業務」を書く"),
    ("{業務: 氷購入, どんな人: 新入生, 何人: だけ, 離れてよい: 60}", "「離れてよい」を書けるのは"),
])
def test_mistakes_in_the_file_are_reported(world, text, message):
    with pytest.raises(RuleError) as e:
        read_rules([yaml.safe_load(text)], world)
    assert message in "\n".join(e.value.errors)


def test_draft(world):
    items, asks = draft(world)
    got = {(x["業務"], x["どんな人"], x["何人"], x.get("できれば", False)) for x in items if "どんな人" in x}
    assert got == {("氷購入", "車を出せる人", "1人以上", False), ("国際閉店チェック", "国際団体部門", "だけ", False),
                   ("朝ご飯", "国際団体部門", "2人以上", True), ("国際団体片付け", "国際団体部門", "だけ", False),
                   ("旗", "新入生", "1人以上", False), ("洗濯", "院生", "だけ", True),
                   ("設営", "他局", "4人まで", False), ("誘導", "企画局", "2人以上", False), ("運営", "企画局", "ちょうど2人", False),
                   ("案内", "国際団体部門", "だけ", False), ("見回り", "国際団体部門", "1人以上", True)}
    assert next(x for x in items if x["業務"] == "見回り")["元の文"] == "黄色い服 / 国団部門を優先的に投入"
    assert [a.split("(")[0] for a in asks] == ["撮影", "見送り", "撤収", "台本", "受付"] and "名簿にいない" in asks[0]
