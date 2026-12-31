"""過去のシフトから、書かれていない人選の決まりの候補を探す。名前はすべて架空。"""

import random

import pytest
from openpyxl import load_workbook

from seeft_diagnose.diagnose import diagnose, main
from seeft_diagnose.fixes import Fix, apply_fixes
from seeft_diagnose.habits import collect_habits, find_habits
from seeft_diagnose.sheet import ANSWER, CHANGE, COUNT, KEEP, KEY, WHO, AnswerError, build_rows, read_answers, write_sheet
from seeft_eval.hard_checks import run_hard_checks
from seeft_method_b.run import generate_shift
from seeft_normalize.schema import Assignment, Availability, IntermediateSchema, Person, Task
from seeft_normalize.slots import build_slots
from seeft_rules.people import apply_rules
from seeft_synth.generate import generate
from test_people_rules import rule
from test_sheet import fill

SLOTS = [s.slot_id for s in build_slots("1日目")]
P = [f"P{i:02d}" for i in range(60)]
POWER, APP = P[:6], P[6:8]  # 会場電力部門6人と、アプリ部門2人。どちらも総務局


def crew(work, *tasks, power="会場電力"):
    """総務局30人(P00〜P29)と企画局30人。work は 業務 → 入った人(1時間ずっと)。"""
    people = [Person(person_id=p, name=p, bureau="総務局" if i < 30 else "企画局", has_car=i % 3 == 0,
                     affiliations=[power] if p in POWER else ["アプリ"] if p in APP else []) for i, p in enumerate(P)]
    return IntermediateSchema(
        people=people, slots=build_slots("1日目"),
        tasks=[Task(**{"task_id": t, "name": f"業務{t}", "owner_bureau": "総務局", "level": 3, "start_time": "09:00",
                       "end_time": "10:00", "min_staff": 1, "opt_staff": 5, "max_staff": 9}
                    | next((x for x in tasks if x["task_id"] == t), {})) for t in dict.fromkeys([*work, *(x["task_id"] for x in tasks)])],
        assignments=[Assignment(person_id=p, slot_id=s, task_id=t, status="assigned")
                     for t, ps in work.items() for p in ps for s in SLOTS[12:16]],
        availability=[Availability(person_id=p, slot_id=s, available=True) for p in P for s in SLOTS],
        meta={"source": "架空45th", "scope": {"day": "1日目"}})


def found(s):
    return [(h.task.task_id, h.who, h.only, h.matched, h.people) for h in find_habits(s)]


def test_only_the_department():
    assert found(crew({"T": [*POWER[:5], P[20]]})) == [("T", ["dept:会場電力"], True, 5, 6)]


def test_a_mixed_group_is_not_a_habit():
    assert found(crew({"T": [*POWER[:2], *P[10:15]], "U": P[20:29], "V": [P[0], P[10]]})) == []


def test_department_with_helpers_from_other_bureaus():
    """他局の応援が多くても、担当局から入った人が偏っていれば見つける。誰もいない時間があれば、候補にしない。"""
    helpers = dict(T=[*POWER[:4], *P[40:46]])
    s = crew(helpers, dict(task_id="T", level=2))
    assert found(s) == [("T", ["dept:会場電力"], False, 4, 4)]
    s.assignments = [a for a in s.assignments if a.person_id not in POWER or a.slot_id != SLOTS[12]]
    assert found(s) == []


def test_small_department_that_is_always_there():
    """2人だけの部門は、偶然の確率だけでは見分けられない。全員がずっとそろっていれば候補にする。"""
    assert found(crew({"T": [*APP, P[20]]})) == [("T", ["dept:アプリ"], True, 2, 3)]
    assert found(crew({"T": [*APP, *P[20:24]]})) == []
    s = crew({"T": [*APP, P[20]]})
    s.assignments = [a for a in s.assignments if a.person_id != APP[1] or a.slot_id != SLOTS[12]]
    assert found(s) == []


def test_common_attribute_is_not_a_habit():
    s = crew({"T": P[10:16]})
    for p in s.people:
        p.health_check = True
    assert found(s) == []  # 全員が検便を出していれば、偏りではない


@pytest.mark.parametrize("seed", range(3))
def test_a_shift_made_without_habits_has_almost_none(seed):
    """決まりを知らずに作ったシフトからは、候補がほとんど出ない。"""
    s, rng = generate(seed), random.Random(seed)
    for p in s.people:
        p.has_car, p.health_check, p.is_rookie = (rng.random() < .4 for _ in range(3))
        p.affiliations = [f"{p.bureau}{rng.randrange(6)}"]
    shift, _ = generate_shift(s, steps=20_000)
    assert len(find_habits(s.model_copy(update={"assignments": shift}))) <= 2


def test_past_years_are_matched_by_name():
    now = crew({}, dict(task_id="A", name="会電対応(2日目)"), dict(task_id="B", name="受付"), dict(task_id="C", name="受付"),
               power="会場電力部門")
    past = crew({"X": POWER, "Y": POWER}, dict(task_id="X", name="会電対応"), dict(task_id="Y", name="受付"))
    (t, [(who, hs)]), = collect_habits(now, [past, past])  # 「受付」は今年2つあるので、どちらか決められない
    assert (t.task_id, who, len(hs)) == ("A", ["dept:会場電力部門"], 2)
    for p in now.people:
        p.affiliations = []
    f, = [f for f in diagnose(now, habits=[past]) if f.kind == "habit"]
    assert "今の名簿に、その部門の人はいない" in f.facts[0] and f.who == []


def questions(s, **kw):
    return [f.task_ids[0] for f in diagnose(s, habits=[s], **kw) if f.kind == "habit"]


def test_only_open_questions_are_asked():
    s = crew({"T": POWER})
    assert questions(s) == ["T"] and not [f for f in diagnose(s) if f.kind == "habit"]
    assert questions(apply_fixes(s, [Fix(task_id="T", keep=True, reason="偶然")])) == []
    ruled = apply_fixes(s, [Fix(task_id="T", reason="確認", member=dict(who=["dept:会場電力"], bound="min", n=1))])
    assert questions(ruled) == []


# ---- 質問票 -------------------------------------------------------------------

def answer(tmp_path, s, cells):
    path = tmp_path / "q.xlsx"
    write_sheet(path, s, diagnose(s, habits=[s]))
    return read_answers([fill(path, {"T": cells})], s)


def test_candidate_is_written_in_the_sheet(tmp_path):
    s = crew({"T": POWER, "U": P[20:25]}, dict(task_id="V", owner_bureau="企画局", min_staff=None))
    write_sheet(tmp_path / "q.xlsx", s, diagnose(s, habits=[s]))
    tabs = {ws.title: list(ws.iter_rows(values_only=True)) for ws in load_workbook(tmp_path / "q.xlsx")}
    header = next(r for r in tabs["総務局"] if KEY in r)
    row = next(r for r in tabs["総務局"] if "T" in r)
    assert row[header.index(WHO)] == "会場電力部門" and row[header.index(COUNT)] is None
    assert "架空45th 1日目の実際のシフトでは、入った6人のうち6人が会場電力部門の人" in row[1]
    assert not any(WHO in r for r in tabs["企画局"])  # 暗黙の決まりの質問がないシートには、欄を付けない


def test_answer_becomes_a_rule(tmp_path):
    s = crew({"T": POWER})
    got = answer(tmp_path, s, {COUNT: "だけ"})
    fixed = apply_fixes(s, got.fixes)
    rule_, = fixed.constraints
    assert (rule_.type, rule_.hardness, rule_.params) == ("member", "hard", dict(task_id="T", who=["dept:会場電力"], bound="all"))
    shift, _ = generate_shift(fixed, steps=2000)
    assert {a.person_id for a in shift if a.task_id == "T"} <= set(POWER)
    assert not run_hard_checks(fixed, shift).violations
    # 答え直せば置き換わり、決まりのファイルを読み込んでも消えない
    again = apply_fixes(fixed, [Fix(task_id="T", reason="訂正", member=dict(who=["car"], bound="min", n=1, soft=True))])
    assert [(c.params["who"], c.hardness) for c in again.constraints] == [(["car"], "soft")]
    assert len(apply_rules(again, [rule("H9:1", "all", "P01", task="T")]).constraints) == 2


@pytest.mark.parametrize("cells, member", [
    ({COUNT: "できれば２人以上", WHO: "車を出せる人、新入生"}, dict(who=["car", "rookie"], bound="min", n=2, soft=True)),
    ({ANSWER: CHANGE, COUNT: "1人以上"}, dict(who=["dept:会場電力"], bound="min", n=1, soft=False)),
])
def test_who_and_count_are_read(tmp_path, cells, member):
    fix, = answer(tmp_path, crew({"T": POWER}), cells).fixes
    assert fix.member.model_dump() == member


def test_untouched_candidate_is_not_an_answer(tmp_path):
    s = crew({"T": POWER})
    assert answer(tmp_path, s, {}).fixes == []
    (tmp_path / "2").mkdir()
    assert [f.keep for f in answer(tmp_path / "2", s, {ANSWER: KEEP}).fixes] == [True]


@pytest.mark.parametrize("cells, message", [
    ({COUNT: "数人"}, "「何人」が読めない"), ({COUNT: "2人"}, "「何人」が読めない"),
    ({COUNT: "だけ", WHO: "音響部門"}, "名簿に1人もいない部門: 音響部門"), ({COUNT: "だけ", WHO: ""}, "「どんな人」が空欄"),
    ({COUNT: "だけ", ANSWER: KEEP}, "右の欄にも書かれている"), ({ANSWER: CHANGE}, "変える値が書かれていない"),
])
def test_unreadable_answers_stop(tmp_path, cells, message):
    with pytest.raises(AnswerError) as e:
        answer(tmp_path, crew({"T": POWER}), cells)
    assert message in str(e.value)


def test_previous_answer_is_shown():
    s = apply_fixes(crew({"T": POWER}), [Fix(task_id="T", reason="確認", member=dict(who=["dept:会場電力"], bound="all"))])
    s.tasks[0].level = None  # 記入漏れとして、もう一度聞かれる
    row, = build_rows(s, diagnose(s))["総務局"].rows
    assert row.previous == "前回の回答: 会場電力部門の人: だけ"


def test_command(tmp_path, monkeypatch, capsys):
    s, src = crew({"T": POWER}), tmp_path / "s.json"
    run = lambda *args: (monkeypatch.setattr("sys.argv", ["x", *map(str, args)]), main())
    src.write_text(s.model_dump_json(), encoding="utf-8")
    run(src, "--habits")
    assert "【暗黙の決まり?】業務T(T)" in capsys.readouterr().out
    bare = tmp_path / "b.json"
    bare.write_text(s.without_reference().model_dump_json(), encoding="utf-8")
    with pytest.raises(SystemExit):
        run(bare, "--habits")
    run(bare, "--habits", src)
    assert "【暗黙の決まり?】" in capsys.readouterr().out
