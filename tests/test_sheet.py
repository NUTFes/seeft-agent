"""記入欄付きの質問票の、書き出しと読み込み。名前はすべて架空。"""

from datetime import time

import pytest
from openpyxl import Workbook, load_workbook

from seeft_diagnose.diagnose import diagnose
from seeft_diagnose.fixes import Fix, apply_fixes
from seeft_diagnose.sheet import (
    ALL_TAB, ANSWER, CHANGE, DROP, KEEP, KEY, MEMO, AnswerError, build_rows,
    read_answers, write_sheet)
from seeft_eval.hard_checks import build_hard_constraints
from seeft_method_b.compiler import plan_headcount
from seeft_method_b.run import generate_shift
from seeft_normalize.schema import Assignment, Availability, Person
from test_diagnose import SLOTS, make_schema


@pytest.fixture
def schema():
    """総務局3名に対し、同じ時間に3名の業務Tと1名の業務U。Vは記入漏れ。"""
    return make_schema(dict(task_id="T", min_staff=3, opt_staff=4, max_staff=5),
                       dict(task_id="U"),
                       dict(task_id="V", owner_bureau=None, level=None, min_staff=None,
                            opt_staff=None, max_staff=None))


def ask(path, schema, **kw):
    write_sheet(path, schema, diagnose(schema, **kw))
    return path


def fill(path, answers, out=None):
    """整理番号 → {列: 値} を書き込む。"""
    wb = load_workbook(path)
    for ws in wb:
        header = next(r for r in ws.iter_rows(values_only=True) if KEY in r)
        for row in ws.iter_rows():
            for name, value in answers.get(row[header.index(KEY)].value, {}).items():
                row[header.index(name)].value = value
    wb.save(out or path)
    return out or path


def answers_of(tmp_path, schema, answers):
    return read_answers([fill(ask(tmp_path / "q.xlsx", schema), answers)], schema)


def test_one_row_per_task_in_the_owner_tab(schema):
    tabs = build_rows(schema, diagnose(schema))
    assert {name: [r.task.task_id for r in tab.rows] for name, tab in tabs.items()} \
        == {ALL_TAB: ["V"], "総務局": ["T"]}  # U は1名なので減らせない
    row = tabs["総務局"].rows[0]
    assert "この業務で3名使っている" in row.text and row.text.count("できますか？") == 1
    assert "他局に頼む" in row.text and row.fields == {"min_staff"}
    assert tabs[ALL_TAB].rows[0].fields == {"min_staff", "opt_staff", "max_staff", "level", "owner_bureau"}


def test_row_does_not_suggest_a_number(schema):
    """何名にすれば解消するかを書くと、答えがその数字に引っ張られる。"""
    text = build_rows(schema, diagnose(schema))["総務局"].rows[0].text
    assert "2名" not in text and "→ 2" not in text


def test_shortage_is_explained_once_above_the_table(tmp_path):
    """業務ごとに「何名足りない」と書くと、その業務だけでの不足に読めてしまう。"""
    s = make_schema(dict(task_id="T", min_staff=4, end_time="08:00"),
                    dict(task_id="U", min_staff=2, start_time="07:00", end_time="07:30"))
    tab = build_rows(s, diagnose(s))["総務局"]
    assert tab.shortages == [
        "06:00〜08:00 総務局の人が1〜3名足りない。一番足りないのは "
        "07:00〜07:30 の3名(07:00 は、必要6名に対し、出勤できるのは3名)。",
        "07:00〜07:30 全局の人を合わせても2名足りない(07:00 は、必要6名に対し、出勤できるのは4名)。"]
    assert [r.shortages for r in tab.rows] == [[1, 2], [1, 2]]
    assert all("上の不足1・不足2の時間" in r.text for r in tab.rows)
    assert not any("足りない" in r.text for r in tab.rows)
    ws = load_workbook(ask(tmp_path / "q.xlsx", s))["総務局"]
    column = [str(c.value) for c in ws["A"]]
    assert sum("足りないのは" in x for x in column) == 1
    assert column.index("不足1: " + tab.shortages[0]) < column.index("業務")


def test_each_shortage_has_its_own_number():
    s = make_schema(dict(task_id="T", min_staff=4, end_time="06:30"),
                    dict(task_id="U", min_staff=4, start_time="09:00", end_time="09:30"))
    tab = build_rows(s, diagnose(s))["総務局"]
    assert len(tab.shortages) == 2
    for row in tab.rows:
        n, = row.shortages
        assert tab.shortages[n - 1].startswith(row.task.start_time) and f"不足{n}の時間" in row.text
    # 幅のない不足では「一番足りない」と書かない
    assert not any("一番" in x for x in tab.shortages)


def test_answers_resolve_the_contradiction(tmp_path, schema):
    got = answers_of(tmp_path, schema, {
        "T": {ANSWER: CHANGE, "最低人数": "２名", MEMO: "去年は2名で回った"},
        "V": {"最低人数": 1, "開始": "7:00", "終了": time(8, 0), "入れる人": "誰でもよい",
              "管轄": "執行部"}})
    assert not got.unanswered
    fixed = apply_fixes(schema, got.fixes)
    v = next(t for t in fixed.tasks if t.task_id == "V")
    assert (v.start_time, v.end_time, v.min_staff, v.level, v.owner_bureau, v.is_cross_bureau) \
        == ("07:00", "08:00", 1, 1, "執行部", True)
    assert diagnose(fixed) == []
    assert plan_headcount(fixed, build_hard_constraints(fixed)).shortages == 0
    assert any("去年は2名で回った" in x["reason"] for x in fixed.meta["rule_fixes"])


def test_keep_is_not_asked_again_but_contradiction_stays(tmp_path, schema):
    got = answers_of(tmp_path, schema, {"T": {ANSWER: KEEP}, "V": {ANSWER: KEEP}})
    fixed = apply_fixes(schema, got.fixes)
    assert [t.model_dump() for t in fixed.tasks] == [t.model_dump() for t in schema.tasks]
    tabs = build_rows(fixed, diagnose(fixed))
    assert "前回の回答: 今のままでよい" in tabs["総務局"].rows[0].text
    # V は人数が空欄。「今のままでよい」では何人か分からないので、もう一度聞く
    v, = tabs[ALL_TAB].rows
    assert v.text.startswith("前回の回答: 今のままでよい") and "何名必要か" in v.text


def test_dropped_task_needs_nobody(tmp_path, schema):
    got = answers_of(tmp_path, schema, {"T": {ANSWER: DROP}, "V": {ANSWER: DROP}})
    fixed = apply_fixes(schema, got.fixes)
    assert diagnose(fixed) == []
    plan = plan_headcount(fixed, build_hard_constraints(fixed))
    assert plan.shortages == 0 and not any(n for (tid, *_), n in plan.counts.items() if tid == "T")


@pytest.mark.parametrize("cells, staff, moved", [
    ({"最低人数": 1}, (1, 4, 5), 0),
    ({"最低人数": 6}, (6, 6, 6), 2),
    ({"最大人数": 2}, (2, 2, 2), 2),
    ({"適性人数": 2}, (2, 2, 5), 1),
])
def test_other_headcounts_follow_the_written_one(tmp_path, schema, cells, staff, moved):
    got = answers_of(tmp_path, schema, {"T": cells})
    t = apply_fixes(schema, got.fixes).tasks[0]
    assert (t.min_staff, t.opt_staff, t.max_staff) == staff and len(got.adjusted) == moved


def test_unanswered_and_memo_are_reported(tmp_path, schema):
    got = answers_of(tmp_path, schema, {"T": {MEMO: "局長に確認中"}})
    assert got.fixes == [] and got.unanswered == {"総務局": 1, ALL_TAB: 1}
    assert "未回答 2件" in got.summary() and "局長に確認中" in got.summary()


@pytest.mark.parametrize("cells, message", [
    ({"最低人数": "2〜3"}, "「最低人数」が読めない: 2〜3"),
    ({"開始": "朝"}, "「開始」が読めない"),
    ({"終了": "05:00"}, "終了(05:00)が開始(06:00)以前"),
    ({"管轄": "架空局"}, "「管轄」が読めない"),
    ({"入れる人": "ベテラン"}, "「入れる人」が読めない"),
    ({"最低人数": 3, "最大人数": 2}, "大小が逆"),
    ({ANSWER: "OK"}, "選択肢にない"),
    ({ANSWER: CHANGE}, "変える値が書かれていない"),
    ({ANSWER: KEEP, "最低人数": 2}, "右の欄にも書かれている"),
    ({"業務": "別の業務"}, "このデータの業務と合わない"),
    ({KEY: "Z"}, "このデータの業務と合わない"),
])
def test_unreadable_answers_stop(tmp_path, schema, cells, message):
    with pytest.raises(AnswerError) as e:
        answers_of(tmp_path, schema, {"T": cells})
    assert message in str(e.value) and "総務局" in str(e.value)


def test_all_mistakes_are_listed_at_once(tmp_path, schema):
    with pytest.raises(AnswerError) as e:
        answers_of(tmp_path, schema, {"T": {"最低人数": "?"}, "V": {"開始": "朝", "終了": "夜"}})
    assert len(e.value.errors) == 3


def test_each_bureau_may_return_its_own_copy(tmp_path, schema):
    q = ask(tmp_path / "q.xlsx", schema)
    a = fill(q, {"T": {"最低人数": 2}}, tmp_path / "a.xlsx")
    b = fill(q, {"V": {ANSWER: DROP}}, tmp_path / "b.xlsx")
    got = read_answers([a, b], schema)
    assert {f.task_id for f in got.fixes} == {"T", "V"} and not got.unanswered
    c = fill(q, {"T": {"最低人数": 1}}, tmp_path / "c.xlsx")
    with pytest.raises(AnswerError, match="食い違う"):
        read_answers([a, c], schema)


def test_not_a_questionnaire(tmp_path, schema):
    (tmp_path / "a.xlsx").write_text("x")
    Workbook().save(tmp_path / "b.xlsx")
    with pytest.raises(AnswerError) as e:
        read_answers([tmp_path / "a.xlsx", tmp_path / "b.xlsx"], schema)
    assert "開けない" in e.value.errors[0] and "見つからない" in e.value.errors[1]


def test_questions_without_a_task_are_answered_in_the_memo(tmp_path):
    s = make_schema(dict(task_id="T", min_staff=3, end_time="08:00"))
    s.availability = [a for a in s.availability if a.person_id != "X"]
    rows = build_rows(s, diagnose(s))
    assert "休憩に回せる人" in rows["総務局"].rows[0].title and "X" in rows["企画局"].rows[0].text
    got = answers_of(tmp_path, s, {"-": {MEMO: "提出を頼んだ"}})
    assert got.fixes == [] and any("提出を頼んだ" in n for n in got.notes)


def test_only_single_person_tasks_become_one_question():
    s = make_schema(*[dict(task_id=t) for t in "TUVW"])
    row, = build_rows(s, diagnose(s))["総務局"].rows
    assert row.task is None and "業務T、業務U、業務V、業務W" in row.text


def test_past_gap_is_not_asked_again_after_an_answer():
    s = make_schema(dict(task_id="T", min_staff=2))
    assert [f.kind for f in diagnose(s, use_past=True)] == ["past_gap"]
    assert diagnose(apply_fixes(s, [Fix(task_id="T", keep=True, reason="確認")]), use_past=True) == []


def test_small_gap_is_asked_only_if_absent_people_may_have_been_counted():
    """最低4名に3名。ふだんは聞かないが、担当局に1日中来られない人がいれば、その人も数えた人数かもしれない。"""
    def gap(away):
        s = make_schema(dict(task_id="T", min_staff=4))
        s.people += [Person(person_id=p, name=p, bureau="総務局") for p in ("C", "D")]
        s.assignments = [Assignment(person_id=p, slot_id=x, task_id="T", status="assigned") for p in ("A", "B", "C") for x in SLOTS]
        s.availability = [Availability(person_id=p, slot_id=x, available=False) for p, n in away.items() for x in SLOTS[:n]]
        return [f for f in diagnose(s, use_past=True) if f.kind == "past_gap"]
    assert gap({}) == gap({"D": 71}) == []
    found, = gap({"D": 72})
    assert "総務局には、この日ずっと来られない人が1名いる" in found.facts[-1]


def test_formula_like_name_stays_text(tmp_path):
    s = make_schema(dict(task_id="T", name="=1+1", min_staff=4))
    ws = load_workbook(ask(tmp_path / "q.xlsx", s))["総務局"]
    cell, = (c for c in ws["A"] if c.value == "=1+1")
    assert cell.data_type == "s"


def test_only_the_questions_with_the_largest_effect_are_kept(tmp_path):
    """影響の大きい順に選び、並びは元のまま。省いた数をシートに書き、答えた後は次の質問が出てくる。"""
    s = make_schema(*[dict(task_id=f"T{n}", min_staff=n, end_time="06:15" if n < 5 else None) for n in (2, 6, 3, 4)],
                    dict(task_id="X", name="企画の業務", min_staff=2, owner_bureau="企画局"))
    found = diagnose(s, use_past=True)
    every = [r.task.task_id for r in build_rows(s, found)["総務局"].rows]
    tab = build_rows(s, found, top=2)["総務局"]
    kept = {r.task.task_id for r in tab.rows}
    assert set(every) == {"T2", "T3", "T4", "T6"} and kept == {"T6", "T4"} and tab.left_out == 2
    assert [r.task.task_id for r in tab.rows] == [t for t in every if t in kept]
    assert len(build_rows(s, found, top=2)["企画局"].rows) == 1  # 局ごとに数える
    write_sheet(tmp_path / "q.xlsx", s, found, top=2)
    text = [c.value for c in load_workbook(tmp_path / "q.xlsx")["総務局"]["A"]]
    assert any("残りの2問" in str(x) for x in text)
    fixed = apply_fixes(s, [Fix(task_id="T4", min_staff=0, reason="確認")])
    assert "T3" in {r.task.task_id for r in build_rows(fixed, diagnose(fixed, use_past=True), top=2)["総務局"].rows}


def test_question_about_the_whole_bureau_is_always_kept():
    s = make_schema(*[dict(task_id=f"T{n}", min_staff=n) for n in (2, 6, 3)])
    s.availability = [Availability(person_id="A", slot_id=SLOTS[0], available=True)]
    rows = build_rows(s, diagnose(s, use_past=True), top=1)["総務局"].rows
    assert len(rows) == 1 and rows[0].title.startswith("希望データがない人が")


def test_no_findings_still_writes_a_file(tmp_path):
    assert write_sheet(tmp_path / "q.xlsx", make_schema(), []) == {}
    assert len(SLOTS) == 72 and (tmp_path / "q.xlsx").exists()


def test_meal_time_can_be_answered(tmp_path):
    s = make_schema(dict(task_id="M", name="夜 食事", opt_staff=1, max_staff=1,
                         start_time="08:30", end_time="21:00"))
    row, = build_rows(s, diagnose(s))["総務局"].rows
    assert "書き間違い" in row.text and row.fields == {"start_time", "end_time", "meal_slots"}
    got = answers_of(tmp_path, s, {"M": {"開始": "20:30", "終了": "21:30"}})
    assert diagnose(apply_fixes(s, got.fixes)) == []


@pytest.mark.parametrize("written, slots", [
    ("30分", 2), ("1時間", 4), ("1時間半", 6), ("1時間30分", 6), ("1.5時間", 6), ("６０分", 4),
    (45, 3), ("1:00", 4), (time(0, 30), 2)])
def test_meal_length_can_be_answered(tmp_path, written, slots):
    s = make_schema(dict(task_id="M", name="昼食", opt_staff=1, max_staff=1,
                         start_time="12:00", end_time="15:00"))
    got = answers_of(tmp_path, s, {"M": {"食事の長さ": written}})
    fixed = apply_fixes(s, got.fixes)
    assert fixed.meal_slots(fixed.tasks[0]) == slots and diagnose(fixed) == []
    meal, = (c for c in build_hard_constraints(fixed) if c.type == "meal")
    assert meal.params["slots"] == slots
    shift, _ = generate_shift(fixed, steps=0)
    assert sum(a.person_id == "A" and a.task_id == "M" for a in shift) == slots


@pytest.mark.parametrize("written", ["20分", "長め", "0分"])
def test_unreadable_meal_length(tmp_path, written):
    s = make_schema(dict(task_id="M", name="昼食", opt_staff=1, max_staff=1))
    with pytest.raises(AnswerError, match="「食事の長さ」が読めない"):
        answers_of(tmp_path, s, {"M": {"食事の長さ": written}})


def test_long_meal_in_a_short_window_is_asked_again(tmp_path):
    """1時間の昼食を12時台だけで取ると業務が止まる。それでよいかを、前回の回答を添えて聞く。"""
    s = make_schema(dict(task_id="M", name="昼食", opt_staff=1, max_staff=1,
                         start_time="12:00", end_time="13:00"))
    fixed = apply_fixes(s, answers_of(tmp_path, s, {"M": {"食事の長さ": "1時間"}}).fixes)
    row, = build_rows(fixed, diagnose(fixed))["総務局"].rows
    assert "前回の回答: 食事の長さを1時間に変更" in row.text and "業務が止まる" in row.text
    kept = apply_fixes(fixed, [Fix(task_id="M", keep=True, reason="確認")])
    assert diagnose(kept) == [] and kept.tasks[0].meal_slots == 4


def test_meal_column_appears_only_where_needed(tmp_path, schema):
    schema.tasks.append(make_schema(dict(task_id="M", name="昼食", opt_staff=1, max_staff=1,
                                         start_time="12:00", end_time="14:00")).tasks[0])
    q = ask(tmp_path / "q.xlsx", schema)
    has = {ws.title: any("食事の長さ" in r for r in ws.iter_rows(values_only=True))
           for ws in load_workbook(q)}
    assert has == {ALL_TAB: False, "総務局": True}
    with pytest.raises(AnswerError, match="食事ではない業務"):
        read_answers([fill(q, {"T": {"食事の長さ": "30分"}})], schema)
    with pytest.raises(ValueError, match="食事ではない"):
        apply_fixes(schema, [Fix(task_id="T", meal_slots=2, reason="x")])
