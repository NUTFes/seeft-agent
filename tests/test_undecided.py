"""人数の決まっていない業務。推測で人を入れず、過去の実績を添えて聞く。名前はすべて架空。"""

import pytest
from openpyxl import load_workbook

from seeft_diagnose.diagnose import diagnose
from seeft_diagnose.fixes import Fix, apply_fixes
from seeft_diagnose.sheet import build_rows
from seeft_eval.fidelity import run_fidelity
from seeft_export.table import ShiftTable, write_xlsx
from seeft_method_b.run import default_declarations, generate_shift
from seeft_normalize.past import add_past_staff
from seeft_normalize.pipeline import build_schema
from seeft_normalize.schema import Assignment, Constraint, Person
from seeft_normalize.source import Issues, SourceError, load_format
from seeft_normalize.tasks import normalize_tasks
from test_diagnose import SLOTS, make_schema
from test_source import TASKS, data, save, wishes  # noqa: F401  data は fixture

BLANK = dict(min_staff=None, opt_staff=None, max_staff=None)


def put(task, people, slots):
    return [Assignment(person_id=p, slot_id=SLOTS[i], task_id=task, status="assigned")
            for p in people for i in slots]


def blank(word=None, reference=(), **kw):
    """T は人数が空欄か word。6:00–6:30 の2コマ。"""
    s = make_schema(dict(task_id="T", staff_raw=dict.fromkeys(("min", "opt", "max"), word), **BLANK, **kw),
                    reference=reference)
    s.meta["source"] = "44th"
    return s


def with_past(s, past=None):
    add_past_staff(s, past or s)
    return s


def question(s):
    row, = build_rows(s, diagnose(s))["総務局"].rows
    return row.text


def staffed(s, declarations=None):
    return {a.person_id for a in generate_shift(s, declarations, steps=2000)[0] if a.task_id == "T"}


def read_staff(tmp_path, *cells):
    save(tmp_path / "t.csv", [TASKS[0], ["受付", "1日目", "", "9:00", "10:00", "広報局", "1", *cells]])
    fmt = load_format()
    fmt.columns["tasks"] |= {"name": ["業務名"], "day": ["実施日"], "owner": ["担当局"], "min_staff": ["必要人数"]}
    people = [Person(person_id=str(i), name=str(i), bureau="広報局") for i in range(9)]
    issues = Issues()
    t, = normalize_tasks(tmp_path / "t.csv", people, fmt, issues)
    return (t.min_staff, t.opt_staff, t.max_staff), t.staff_word, issues.warnings


def test_word_without_a_number_is_not_guessed(tmp_path):
    staff, word, notes = read_staff(tmp_path, "気合い", "気合い", "気合い")
    assert staff == (None, None, None) and word == "気合い" and not any("読めない" in n for n in notes)
    assert read_staff(tmp_path, "気合い", "", "")[:2] == ((None, None, None), "気合い")
    # 最大だけなら、必要な人数は分かっている。上限がないとみなす
    assert read_staff(tmp_path, "5", "6", "気合い")[:2] == ((5, 6, 9), None)


@pytest.mark.parametrize("word", [None, "気合い"])
def test_nobody_is_placed_until_answered(word):
    s = with_past(blank(word))
    assert staffed(s) == set()
    assert "誰も割り当てない" in question(s) and "44thの実際のシフトには、誰も入っていない" in question(s)
    # 「今のままでよい」では何人か分からないので、もう一度聞く
    assert "何名必要か" in question(apply_fixes(s, [Fix(task_id="T", keep=True, reason="x")]))
    assert diagnose(apply_fixes(s, [Fix(task_id="T", max_staff=0, reason="不要")])) == []
    fixed = apply_fixes(s, [Fix(task_id="T", min_staff=2, reason="確認")])
    assert diagnose(fixed) == [] and len(staffed(fixed)) >= 2
    # 宣言で人数が決まっていれば入れる
    rule = Constraint(constraint_id="X", type="staff_min", hardness="hard", params={"task_id": "T", "n": 3})
    assert len(staffed(s, [*default_declarations(s), rule])) == 3


def test_past_headcount_becomes_a_provisional_target():
    s = with_past(blank(reference=put("T", "AB", [0, 1]) + put("T", "C", [1, 5])))
    t, = s.tasks
    assert (t.min_staff, t.opt_staff, t.max_staff, t.staff_from_past) == (None, 3, None, True)  # 2名と3名
    assert "仮の適性人数" in question(s) and "44thの実際のシフトでは、06:00〜06:30に3名" in question(s)
    assert len(staffed(s)) == 3
    kept = apply_fixes(s, [Fix(task_id="T", keep=True, reason="確認")])
    assert diagnose(kept) == [] and kept.tasks[0].opt_staff == 3 and not kept.tasks[0].staff_from_past


def test_word_shows_the_past_but_does_not_use_it():
    s = with_past(blank("気合い", reference=put("T", "AB", [0, 1])))
    assert s.is_undecided(s.tasks[0]) and staffed(s) == set()
    assert "「気合い」とあり、何名必要か分からない" in question(s) and "06:00〜06:30に2名" in question(s)


@pytest.mark.parametrize("when, where, others", [
    ({}, "登録と違う時間の08:00", False), (dict(start_time=None, end_time=None), "では、08:00", True)])
def test_people_outside_the_registered_time_are_only_mentioned(when, where, others):
    s = with_past(blank(reference=put("T", "AB", [8, 9]), **when))
    assert s.is_undecided(s.tasks[0])
    assert f"{where}〜08:30に2名" in question(s) and ("ほかの空欄も" in question(s)) == others


def test_past_of_another_year_is_matched_by_name():
    past = blank(reference=put("T", "AB", [0, 1]))
    now = blank(name="業務T ")
    now.tasks[0].task_id = "T9"
    assert add_past_staff(now, past) == [] and now.tasks[0].opt_staff == 2
    renamed = blank(name="新しい業務")
    assert add_past_staff(renamed, past) == ["新しい業務"] and renamed.is_undecided(renamed.tasks[0])
    past.tasks.append(past.tasks[0].model_copy(update={"task_id": "T2"}))  # どちらの実績か分からない
    assert add_past_staff(blank(), past) == ["業務T"]


def test_copied_headcounts_do_not_raise_the_fidelity():
    reference = put("T", "AB", [0, 1])
    s = with_past(blank(reference=reference))
    assert run_fidelity(s, reference, reference).reference_assigned == 0
    decided = apply_fixes(s, [Fix(task_id="T", opt_staff=2, reason="確認")])
    assert run_fidelity(decided, reference, reference).cell_match == 1


def test_table_marks_what_needs_confirmation(tmp_path):
    s = make_schema(dict(task_id="T", **BLANK), dict(task_id="U", **BLANK), dict(task_id="V"),
                    reference=put("U", "AB", [0, 1]))
    with_past(s)
    write_xlsx(tmp_path / "s.xlsx", ShiftTable(s, put("V", "A", [0, 1]) + put("U", "B", [0, 1])))
    ws = load_workbook(tmp_path / "s.xlsx")["業務ごとの人数"]
    row = {r[0].value: r for r in ws.iter_rows(min_row=4)}
    yellow = {name: r[3].fill.fgColor.rgb.endswith("FFD966") for name, r in row.items()}
    assert yellow == {"業務T": True, "業務U": True, "業務V": False}
    assert all(row[n][7].fill.fgColor.rgb.endswith("FFD966") for n in ("業務T", "業務U"))
    assert row["業務T"][3].value == "未定" and row["業務U"][4].value == "仮 2" and "2件" in ws["A2"].value


def test_pipeline_takes_last_years_shift(data):  # noqa: F811
    tasks = [r if r[0] != "会計" else [*r[:7], "", "", ""] for r in TASKS]
    save(data / "45th_業務一覧.csv", tasks)
    assert build_schema(data, "1日目").tasks[1].past_staff is None  # 過去のシフトがない
    save(data / "45th_完成_1日目.csv", wishes(架空三郎=dict.fromkeys(["9:00", "9:15", "9:30"], "会計")))
    past = build_schema(data, "1日目")
    (data / "45th_完成_1日目.csv").unlink()
    t = build_schema(data, "1日目", past=past).tasks[1]
    assert (t.opt_staff, t.staff_from_past, t.past_staff.source) == (1, True, "45th")
    with pytest.raises(SourceError, match="別の日"):
        build_schema(data, "2日目", past=past)
    save(data / "45th_業務一覧.csv", [["新会計" if c == "会計" else c for c in r] for r in tasks])
    issues = Issues()
    build_schema(data, "1日目", issues=issues, past=past)
    assert "同じ名前の業務もない(1件): 新会計" in "\n".join(issues.warnings)
