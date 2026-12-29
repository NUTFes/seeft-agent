"""シフトを表の形で書き出す。名前はすべて架空。"""

import csv

import pytest
from openpyxl import load_workbook

from seeft_eval.hard_checks import run_hard_checks
from seeft_export.table import PROFILE, ShiftTable, main, write_csv, write_xlsx
from seeft_method_b.run import generate_shift
from seeft_normalize.assignments import normalize_assignments
from seeft_normalize.schema import Assignment
from seeft_normalize.source import Issues, load_format
from seeft_synth.generate import generate
from test_diagnose import SLOTS, make_schema


def cell(pid, slot, status, task=None, raw=None):
    return Assignment(person_id=pid, slot_id=SLOTS[slot], task_id=task, status=status, raw=raw)


def read_back(path, schema):
    """書き出した表を、元データを読む正規化レイヤーで読み直す。"""
    issues = Issues()
    out = normalize_assignments(path, schema.slots[0].day, schema.people, schema.tasks,
                                schema.tasks, load_format(), issues)
    assert not issues.errors
    return {(a.person_id, a.slot_id): (a.status, a.task_id) for a in out}


def as_cells(shift):
    return {(a.person_id, a.slot_id): (a.status, a.task_id) for a in shift}


@pytest.fixture
def small():
    s = make_schema(dict(task_id="T", min_staff=2, color="#102030"),
                    dict(task_id="M", name="昼食", start_time="12:00", end_time="13:00", max_staff=1),
                    dict(task_id="U", name="=受付", start_time="09:00", end_time="09:30"))
    s.people[0].dept_raw, s.people[0].grade, s.people[0].is_rookie = "受付部門, 局長", "B3", True
    s.people[1].affiliations = ["案内部門", "会計部門"]
    return s


SHIFT = [cell("A", 0, "assigned", "T"), cell("A", 1, "break"), cell("A", 2, "break"),
         cell("B", 0, "standby"), cell("B", 1, "unassigned"), cell("A", 24, "assigned", "M"),
         cell("A", 12, "assigned", "U")]


def test_csv_has_the_familiar_layout(tmp_path, small):
    write_csv(tmp_path / "s.csv", ShiftTable(small, SHIFT))
    top, head, a, b, *_ = csv.reader(open(tmp_path / "s.csv", encoding="utf-8-sig", newline=""))
    assert head[:8] == [*PROFILE, "6:00", "6:15"] and head[-1] == "23:45" and len(head) == 78
    assert top == ["", "", *head[2:]]
    assert a[:10] == ["A", "総務局", "受付部門, 局長", "2", "B3", "TRUE", "業務T", "休憩", "休憩", ""]
    assert b[:8] == ["B", "総務局", "案内部門、会計部門", "0", "", "FALSE", "院講待機", ""]


@pytest.mark.parametrize("reason, shown", [
    ("バイト", "バイト"), ("シフト本体: 欠席", "欠席"), (None, "不可"), (" ", "不可"),
    ("業務T", "不可"), ("休憩", "不可")])  # そのまま書くと、仕事や休憩に見える
def test_absence_shows_its_reason(tmp_path, small, reason, shown):
    v = next(v for v in small.availability if (v.person_id, v.slot_id) == ("C", SLOTS[0]))
    v.available, v.reason = False, reason
    shift = [cell("C", 0, "unavailable")]
    table = ShiftTable(small, shift)
    assert table.cells["C"][0][0] == shown
    write_csv(tmp_path / "s.csv", table)
    assert read_back(tmp_path / "s.csv", small)["C", SLOTS[0]] == ("unavailable", None)


@pytest.mark.parametrize("seed", range(3))
def test_generated_shift_survives_the_round_trip(tmp_path, seed):
    s = generate(seed)
    shift, plan = generate_shift(s, steps=0)
    table = ShiftTable(s, shift)
    write_csv(tmp_path / "s.csv", table)
    assert read_back(tmp_path / "s.csv", s) == as_cells(shift)
    short = {(t.task_id, sid) for t, _, lacking in table.headcounts() for sid in lacking}
    assert len(short) == run_hard_checks(s, shift).counts["staff_min"] == plan.shortages


def test_workbook_shows_colors_and_shortages(tmp_path, small):
    write_xlsx(tmp_path / "s.xlsx", ShiftTable(small, SHIFT))
    people, tasks = load_workbook(tmp_path / "s.xlsx")
    assert people["G3"].value == "業務T" and people["G3"].fill.fgColor.rgb.endswith("102030")
    assert people["G3"].font.color.rgb.endswith("FFFFFF")  # 濃い色の上は白い文字
    assert people["S3"].value == "=受付" and people["S3"].data_type == "s"
    rows = {r[0]: r for r in tasks.iter_rows(min_row=4, values_only=True)}
    assert rows["業務T"][3:10] == (2, 9, 9, 2, 1, 0, None)  # 最低2名に、6:00は1名、6:15は0名
    assert rows["昼食"][3:7] == ("全員", None, None, None)  # 食事の人数の欄は仮の値
    assert "3か所" in tasks["A2"].value  # 業務Tの2コマと、9:15の受付


def test_what_a_table_cannot_express(small):
    with pytest.raises(ValueError, match="2つの割り当て"):
        ShiftTable(small, [cell("A", 0, "assigned", "T"), cell("A", 0, "break")])
    with pytest.raises(ValueError, match="名前の分からない業務"):
        ShiftTable(small, [cell("A", 0, "assigned", "T999")])
    small.tasks[2].name = "業務T"
    assert ShiftTable(small, SHIFT).same_names == ["業務T"]


def test_command_line(tmp_path, small, monkeypatch, capsys):
    (tmp_path / "schema.json").write_text(small.model_dump_json(), encoding="utf-8")
    (tmp_path / "shift.json").write_text(
        "[" + ",".join(a.model_dump_json() for a in SHIFT) + "]", encoding="utf-8")
    argv = ["table", str(tmp_path / "schema.json"), str(tmp_path / "shift.json"), "--out",
            str(tmp_path / "s.xlsx"), str(tmp_path / "s.csv")]
    monkeypatch.setattr("sys.argv", argv)
    main()
    before = (tmp_path / "s.csv").read_bytes()
    with pytest.raises(SystemExit):  # 手で直した表を消さない
        main()
    assert "すでにある" in capsys.readouterr().err and (tmp_path / "s.csv").read_bytes() == before


def test_44th_reference_goes_back_to_the_original_table(tmp_path, schema):
    """参照シフトを書き出すと、元の表と同じセルになる。"""
    from conftest import DATA
    write_csv(tmp_path / "s.csv", ShiftTable(schema, schema.assignments))
    key = lambda name: "".join(name.split())
    load = lambda p: {key(r[0]): r for r in csv.reader(open(p, encoding="utf-8-sig", newline="")) if key(r[0])}
    ours, original = load(tmp_path / "s.csv"), load(DATA / "44th_シフト_ver0 - 1日目_晴れ.csv")
    assert ours.keys() == original.keys()
    for name, row in original.items():
        assert ours[name][6:] == [c.strip() for c in row[6:]]
        assert ours[name][1:3] + ours[name][4:5] == row[1:3] + row[4:5]
