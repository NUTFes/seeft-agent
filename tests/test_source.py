"""別の年の元データを読めるか。データはすべて架空で、書式をわざと 44th から変えてある。"""

import csv

import pytest
import yaml

from seeft_diagnose.diagnose import diagnose
from seeft_eval.hard_checks import build_hard_constraints
from seeft_method_b.compiler import plan_headcount
from seeft_normalize.pipeline import build_schema
from seeft_normalize.source import Issues, SourceError, load_format

TIMES = [f"{h}:{m:02d}" for h in range(6, 22) for m in (0, 15, 30, 45)]
FORMAT = {
    "edition": 46,
    "files": {"roster": "46th_委員一覧.csv", "tasks": "46th_業務一覧.csv",
              "wishes": "46th_出勤希望_*.csv", "shift": {"1日目": "46th_完成_1日目.csv"}},
    "cross_bureaus": ["三役"],
    "columns": {
        "roster": {"name": "氏名", "bureau": "所属", "remark": "役職"},
        "tasks": {"name": "業務名", "day": "実施日", "owner": "担当局", "min_staff": "必要人数"},
        "grid": {"name": "氏名"},
    },
    "words": {"break": "昼休み", "present": ["○", "就寝"]},
}
ROSTER = [["氏名", "所属", "役職", "学年", "検便"],
          ["架空　一郎", "広報局", "46th局長", "B3", "TRUE"],
          ["架空 二郎", "広報局", "44th局長", "M1", "FALSE"],
          ["架空 三郎", "会計局", "", "B1", ""]]
TASKS = [["業務名", "実施日", "天気", "開始時間", "終了時間", "担当局", "レベル", "必要人数", "適性人数", "最大人数"],
         ["受付(本部)", "１日目", "晴れ", "9:00", "10:00", "広報局", "Lv2", "1人", "2名", "2"],
         ["会計", "1日目", "", "09:00:00", "10:00", "会計局", "レベル1", "1", "1", "1"],
         ["昼休み", "1日目", "", "12:00", "13:00", "三役", "", "", "", ""],
         ["片付け", "2日目", "", "18:00", "19:00", "三役", "3", "1", "2", "3"]]


def wishes(**cells):
    """人名 → {時刻: セル}。指定のないセルは空欄。"""
    return [["氏名", *TIMES]] + [[name, *(marks.get(t, "") for t in TIMES)]
                               for name, marks in cells.items()]


# 名簿は「架空　一郎」、希望は「架空一郎」のように、空白の入れ方も揃っていない
WISHES = wishes(架空一郎={"9:00": "○", "9:15": "授業"}, 架空二郎={}, 架空三郎={"6:00": "就寝中"})


def save(path, rows, notes=1, encoding="utf-8"):
    with open(path, "w", encoding=encoding, newline="") as f:
        csv.writer(f).writerows([["注意書き"]] * notes + rows)


@pytest.fixture
def data(tmp_path):
    save(tmp_path / "46th_委員一覧.csv", ROSTER, notes=3, encoding="cp932")
    save(tmp_path / "46th_業務一覧.csv", TASKS, notes=0, encoding="utf-8-sig")
    save(tmp_path / "46th_出勤希望_1日目.csv", WISHES)
    set_format(tmp_path, FORMAT)
    return tmp_path


def set_format(data, fmt):
    (data / "format.yaml").write_text(yaml.safe_dump(fmt, allow_unicode=True), encoding="utf-8")


def errors(data):
    with pytest.raises(SourceError) as e:
        build_schema(data, "1日目")
    return e.value.errors


def warnings(data):
    issues = Issues()
    build_schema(data, "1日目", issues=issues)
    return "\n".join(issues.warnings)


def replaced(rows, old, new):
    return [[new if c == old else c for c in r] for r in rows]


def test_reads_another_year_without_a_finished_shift(data):
    s = build_schema(data, "1日目")
    assert s.meta["source"] == "46th" and s.assignments == []
    assert [(p.name, p.bureau, p.is_current_lead, p.is_alumni_lead, p.is_grad)
            for p in s.people] == [("架空 一郎", "広報局", True, False, False),
                                   ("架空 二郎", "広報局", False, True, True),
                                   ("架空 三郎", "会計局", False, False, False)]
    assert [(t.name, t.day, t.level, t.start_time, t.min_staff, t.opt_staff, t.is_cross_bureau)
            for t in s.tasks] == [("受付(本部)", "1日目", 2, "09:00", 1, 2, False),
                                  ("会計", "1日目", 1, "09:00", 1, 1, False),
                                  ("昼休み", "1日目", None, "12:00", None, None, True)]
    away = {(a.person_id, a.slot_id): a.reason for a in s.availability if not a.available}
    assert away == {("P001", "1日目_13"): "授業"}
    assert "組み終わったシフトがない" in "".join(s.meta["input_warnings"])


def test_later_steps_run_without_a_finished_shift(data):
    s = build_schema(data, "1日目")
    diagnose(s)
    assert plan_headcount(s, build_hard_constraints(s)).shortages == 0
    # 「昼休み」はその年の状態の語なので、タスクとして人を置かない
    assert s.status_words == {"昼休み", "院講待機"}


def test_finished_shift_is_read_when_it_exists(data):
    rows = wishes(架空一郎={"9:00": "受付（本部）", "9:15": "受付(本郡)", "12:00": "昼休み"},
                  架空二郎={"9:00": "ダンス部"})
    save(data / "46th_完成_1日目.csv", rows)
    cells = {(a.person_id, a.slot_id): (a.status.value, a.task_id)
             for a in build_schema(data, "1日目").assignments}
    assert cells["P001", "1日目_12"] == ("assigned", "T001")
    assert cells["P001", "1日目_13"] == ("unavailable", None)
    assert cells["P001", "1日目_24"] == ("break", None)
    assert cells["P002", "1日目_12"] == ("unavailable", None)
    text = warnings(data)
    assert "受付(本郡) → 受付(本部)?" in text and "ダンス部" in text


def test_all_problems_are_listed_at_once(data):
    """書式を書かずに読むと、違うところが一度に全部出る。"""
    set_format(data, {k: v for k, v in FORMAT.items() if k in ("edition", "files")})
    found = errors(data)
    text = "\n".join(found)
    assert len(found) >= 5
    for expected in ["「名前」の列がない。「氏名」のことかもしれない", "columns.roster.bureau",
                     "「シフト名」の列がない", "「最低人数」の列がない", "columns.grid.name"]:
        assert expected in text


@pytest.mark.parametrize("file, rows, message", [
    ("46th_委員一覧.csv", ROSTER + [ROSTER[1]], "同じ名前が2行"),
    ("46th_委員一覧.csv", replaced(ROSTER, "会計局", ""), "局が空欄"),
    ("46th_業務一覧.csv", replaced(TASKS, "2日目", "9/14"), "知っている日"),
    ("46th_業務一覧.csv", replaced(TASKS, "レベル", "必要人数"), "同じ項目の列"),
    ("46th_出勤希望_1日目.csv", replaced(WISHES, "授業", "OK"), "逆の意味になる"),
    ("46th_出勤希望_1日目.csv", [r[:9] + r[10:] for r in WISHES], "15分刻みで続いていない"),
    ("46th_出勤希望_1日目.csv", [r[:1] for r in WISHES], "時刻の列"),
    ("46th_出勤希望_1日目.csv", wishes(別人甲={}, 別人乙={}), "1人も名簿と一致しない"),
    ("46th_出勤希望_初日.csv", WISHES, "何日目の希望か"),
])
def test_unsafe_input_stops(data, file, rows, message):
    save(data / file, rows)
    assert message in "\n".join(errors(data))


@pytest.mark.parametrize("name, message", [
    ("46th_委員一覧.csv", "名簿のファイルがない"),
    ("46th_業務一覧.csv", "全タスクのファイルがない"),
    ("46th_出勤希望_1日目.csv", "希望のファイルが1つもない"),
])
def test_missing_file_stops(data, name, message):
    (data / name).unlink()
    assert message in "\n".join(errors(data))


@pytest.mark.parametrize("file, rows, message", [
    ("46th_委員一覧.csv", replaced(ROSTER, "TRUE", "提出済"), "「検便」に読めない値。空欄として扱う(1件): 提出済"),
    ("46th_委員一覧.csv", replaced(ROSTER, "検便", "NG日"), "NG日"),
    ("46th_業務一覧.csv", replaced(TASKS, "1人", "数人"), "「必要人数」に読めない値"),
    ("46th_業務一覧.csv", replaced(TASKS, "Lv2", "レベル4"), "「レベル」に読めない値。空欄として扱う(1件): レベル4"),
    ("46th_業務一覧.csv", replaced(TASKS, "9:00", "朝9時"), "「開始時間」に読めない値"),
    ("46th_業務一覧.csv", replaced(TASKS, "会計局", "会計"), "管轄が名簿の局にない"),
    ("46th_出勤希望_1日目.csv", wishes(架空一郎={}, 架空二郎={}, 別人={}), "名簿にない名前"),
    ("46th_出勤希望_1日目.csv", wishes(架空一郎={}, 架空二郎={}), "会計局 1人中1人"),
    ("46th_出勤希望_1日目.csv", [r[:1] + r[9:] for r in WISHES], "06:00〜07:45のうち8コマ"),
    ("46th_出勤希望_1日目.csv", wishes(架空一郎=dict.fromkeys(TIMES, "×"), 架空二郎=dict.fromkeys(TIMES, "×"),
                                架空三郎={}), "希望の半分以上"),
    ("46th_出勤希望_1日目.csv", WISHES + wishes(架空二郎={"9:00": "授業"})[1:], "内容が違う人"),
])
def test_doubtful_input_is_reported(data, file, rows, message):
    save(data / file, rows)
    assert message in warnings(data)


@pytest.mark.parametrize("fmt, message", [
    ({"edtion": 45}, "edtion"),
    ({"columns": {"tasks": {"nmae": "業務名"}}}, "columns.tasks.nmae: 知らない項目"),
    ({"edition": "四十五"}, "edition"),
])
def test_mistake_in_the_format_file_stops(data, fmt, message):
    set_format(data, fmt)
    with pytest.raises(SourceError, match=message):
        load_format(data)


@pytest.mark.parametrize("edition, source", [(41, "41st"), (42, "42nd"), (43, "43rd"), (44, "44th"), (51, "51st")])
def test_source_name(edition, source):
    assert load_format(edition=edition).source == source


@pytest.mark.parametrize("cell, available", [
    ("就寝", True), ("就寝中", True), ("就寝のため参加不可", False), ("就寝(遅刻)", False)])
def test_sleeping_with_an_absence_is_not_read_as_present(data, cell, available):
    save(data / "46th_出勤希望_1日目.csv", wishes(架空一郎={"9:00": cell}, 架空二郎={}, 架空三郎={}))
    got, = [a.available for a in build_schema(data, "1日目").availability
            if (a.person_id, a.slot_id) == ("P001", "1日目_12")]
    assert got == available
    assert ("両方がある" in warnings(data)) != available


def test_min_over_max_without_optimum_is_asked(data):
    head, desk, *rest = TASKS
    save(data / "46th_業務一覧.csv", [head, [*desk[:7], "5", "", "3"], *rest], notes=0)
    assert "最低5・最大3(受付(本部))" in warnings(data)
    s = build_schema(data, "1日目")
    assert (s.tasks[0].min_staff, s.tasks[0].max_staff) == (5, 3)  # 推測で直さない
    assert any("大小が逆(最低5・適性空欄・最大3)" in x for f in diagnose(s) for x in f.facts)


def test_effort_as_the_maximum_never_goes_below_the_minimum(data):
    head, desk, *rest = TASKS
    save(data / "46th_業務一覧.csv", [head, [*desk[:7], "8", "", "気合い"], *rest], notes=0)
    t = build_schema(data, "1日目").tasks[0]
    assert (t.min_staff, t.max_staff) == (8, 8)


@pytest.mark.parametrize("pattern, name, used, message", [
    ("完成_1日目_{weather}.csv", "完成_1日目_晴れ.csv", False, "組み終わったシフトがない"),
    ("完成_1日目_{weather}.csv", "完成_1日目_雨.csv", True, ""),
    ("完成_1日目_*.csv", "完成_1日目_晴れ.csv", False, "組み終わったシフトがない"),
    ("完成_1日目.csv", "完成_1日目.csv", True, "シフトの名前に天気がない"),
])
def test_rainy_day_does_not_use_the_sunny_shift(data, pattern, name, used, message):
    set_format(data, {**FORMAT, "files": {**FORMAT["files"], "shift": {"1日目": pattern}}})
    save(data / name, wishes(架空一郎={"9:00": "会計"}, 架空二郎={}, 架空三郎={}))
    issues = Issues()
    s = build_schema(data, "1日目", "雨", issues=issues)
    assert bool(s.assignments) == used and message in "\n".join(issues.warnings)


@pytest.mark.parametrize("pattern", ["完成_1日目_{weather}.csv", "完成_1日目_*.csv"])
def test_rainy_day_takes_only_absences_from_the_sunny_shift(data, pattern):
    set_format(data, {**FORMAT, "files": {**FORMAT["files"], "shift": {"1日目": pattern}}})
    # 受付(本部)は晴れだけの業務。雨の対象外でも、不在と取り違えない
    save(data / "完成_1日目_晴れ.csv", wishes(
        架空一郎={"9:00": "受付(本部)", "10:00": "バイト"}, 架空二郎={"9:00": "旅行"}, 架空三郎={}))
    issues = Issues()
    s = build_schema(data, "1日目", "雨", issues=issues)
    assert not s.assignments and "不在だけを引き継ぐ" in "\n".join(issues.warnings)
    off = {}
    for a in s.availability:
        if not a.available and (a.reason or "").startswith("シフト本体"):
            off.setdefault(a.person_id, []).append(a.reason)
    ids = {p.name: p.person_id for p in s.people}
    assert off[ids["架空 一郎"]] == ["シフト本体: バイト"]
    assert len(off[ids["架空 二郎"]]) == len(s.slots)  # 不在しか書かれていない人は1日不参加
    assert ids["架空 三郎"] not in off


def test_rainy_shift_wins_over_absences_in_the_sunny_one(data):
    set_format(data, {**FORMAT, "files": {**FORMAT["files"], "shift": {"1日目": "完成_1日目_{weather}.csv"}}})
    save(data / "完成_1日目_晴れ.csv", wishes(架空一郎={"9:00": "会計", "10:00": "バイト"}, 架空二郎={}, 架空三郎={}))
    save(data / "完成_1日目_雨.csv", wishes(架空一郎={"9:00": "会計"}, 架空二郎={}, 架空三郎={}))
    s = build_schema(data, "1日目", "雨")
    assert s.assignments and s.meta["absences_from_shift"] == 0
