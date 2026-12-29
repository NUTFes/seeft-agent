"""手で直したシフト表の読み直しと、直す前との比較。名前はすべて架空。"""

import csv
import json
from datetime import time

import pytest
from openpyxl import load_workbook

from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.report import load_shift
from seeft_export.review import TableError, find_problems, main, read_edited, review
from seeft_export.table import ShiftTable, write_csv, write_xlsx
from seeft_method_b.run import generate_shift
from seeft_normalize.schema import Assignment
from seeft_synth.generate import generate
from test_diagnose import SLOTS, make_schema

BLANK = dict(min_staff=None, opt_staff=None, max_staff=None)


def put(pid, task, *slots):
    return [Assignment(person_id=pid, slot_id=SLOTS[i], task_id=task, status="assigned") for i in slots]


@pytest.fixture
def schema():
    """T は 6:00–7:00 に最低2名(総務局だけ)、U は 6:00–7:00 に最低1名(誰でも)、W は人数が未定。"""
    s = make_schema(dict(task_id="T", min_staff=2, end_time="07:00", max_staff=2),
                    dict(task_id="U", level=1, end_time="07:00"),
                    dict(task_id="W", end_time="07:00", **BLANK), away={("C", 0), ("C", 1)})
    for v in s.availability:
        if not v.available:
            v.reason = "授業"
    return s


@pytest.fixture
def before(schema):
    away = [Assignment(person_id="C", slot_id=SLOTS[i], status="unavailable") for i in (0, 1)]
    return put("A", "T", 0, 1, 2, 3) + put("B", "T", 0, 1, 2, 3) + put("X", "U", 0, 1, 2, 3) + away


def key(shift):
    """空きのコマは、行があってもなくても同じ。"""
    return {(a.person_id, a.slot_id): (a.status.value, a.task_id) for a in shift
            if a.status != "unassigned"}


def edit(tmp_path, schema, before, cells, change=None):
    """書き出した表の {(人, 時刻): 文字} を書き換える。change(ws) で、それ以外の直し方もできる。"""
    path = tmp_path / "edited.xlsx"
    write_xlsx(path, ShiftTable(schema, before))
    wb = load_workbook(path)
    ws = wb["シフト"]
    row = {r[0].value: r for r in ws.iter_rows(min_row=3)}
    col = {c.value: c.column - 1 for c in ws[2]}
    for (pid, at), text in cells.items():
        row[pid][col[at]].value = text
    if change:
        change(ws)
    wb.save(path)
    return read_edited(path, schema, before)


@pytest.mark.parametrize("name", ["s.xlsx", "s.csv"])
def test_untouched_table_changes_nothing(tmp_path, name):
    s = generate(0)
    shift, _ = generate_shift(s, steps=0)
    {"s.xlsx": write_xlsx, "s.csv": write_csv}[name](tmp_path / name, ShiftTable(s, shift))
    after = read_edited(tmp_path / name, s, shift)
    assert key(after) == key(shift) and review(s, shift, after).text() == "変更なし"


def test_reads_what_people_write(tmp_path, schema, before):
    after = key(edit(tmp_path, schema, before, {
        ("A", "6:00"): "休憩", ("A", "6:15"): " 業務Ｕ ", ("A", "6:30"): None, ("A", "6:45"): "不可",
        ("B", "6:00"): "授業", ("C", "6:00"): "業務T", ("C", "6:15"): None}))
    get = lambda pid, i: after.get((pid, SLOTS[i]), ("unassigned", None))
    assert [get("A", i) for i in range(4)] == [
        ("break", None), ("assigned", "U"), ("unassigned", None), ("unavailable", None)]
    assert get("B", 0) == ("unavailable", None)  # ほかの人の不在の理由として使われている文字
    assert get("C", 0) == ("assigned", "T")
    assert get("C", 1) == ("unavailable", None)  # 理由を消しても、出勤できることにはならない


def test_merged_sorted_and_retyped_tables_are_read(tmp_path, schema, before):
    def change(ws):
        ws.merge_cells("G3:J3")                 # A の 6:00–7:00 を1つのセルに
        ws["G3"].value = "業務U"
        ws["G2"].value = time(6, 0)             # 見出しが時刻に変わった
        for a, b in zip(ws[4], ws[6]):          # B と X の行を入れ替えた
            a.value, b.value = b.value, a.value
        ws.parent.copy_worksheet(ws)            # 控えのシートを作った
    after = edit(tmp_path, schema, before, {}, change)
    expected = [a for a in before if a.person_id != "A"] + put("A", "U", 0, 1, 2, 3)
    assert key(after) == key(expected)


@pytest.mark.parametrize("cells, message", [
    ({("A", "6:00"): "業務Tう"}, "「業務Tう」: 「業務T」のことか(A 6:00)"),
    ({("A", "6:00"): "買い出し", ("B", "6:15"): "買い出し"}, "不在にするなら「不可」と書く(A 6:00、B 6:15)"),
    ({("C", "6:00"): "買い出し"}, "「買い出し」: 知らない業務名"),  # もともと不在の人でも、黙って読み飛ばさない
    ({("A", "名前"): "Z"}, "名簿にない名前: Z\n- A の行がない"),
    ({("A", "名前"): "B"}, "A の行がない\n- B の行が2つある"),
    ({("A", "6:30"): "", ("A", "6:45"): "x"}, "「x」"),
])
def test_what_cannot_be_read_stops(tmp_path, schema, before, cells, message):
    with pytest.raises(TableError) as e:
        edit(tmp_path, schema, before, cells)
    assert message in str(e.value)


def test_broken_tables_stop(tmp_path, schema, before):
    with pytest.raises(TableError, match="時刻の列がない: 23:45"):
        edit(tmp_path, schema, before, {}, lambda ws: ws.delete_cols(78))
    with pytest.raises(TableError, match="シートが見つからない"):
        edit(tmp_path, schema, before, {}, lambda ws: ws.delete_rows(2))
    (tmp_path / "x.xlsx").write_text("x")
    with pytest.raises(TableError, match="開けない"):
        read_edited(tmp_path / "x.xlsx", schema, before)
    schema.tasks += [schema.tasks[0].model_copy(update={"task_id": f"N{i}", "name": f"別日{i}"}) for i in range(21)]
    table = ShiftTable(schema, [a for i in range(21) for a in put("A", f"N{i}", i)])
    write_csv(tmp_path / "other.csv", table)
    schema.tasks = schema.tasks[:3]
    with pytest.raises(TableError, match="別の日の表"):
        read_edited(tmp_path / "other.csv", schema, before)


def test_same_name_is_told_apart_by_time(tmp_path, schema, before):
    schema.tasks.append(schema.tasks[1].model_copy(update={
        "task_id": "U2", "start_time": "08:00", "end_time": "09:00"}))
    after = key(edit(tmp_path, schema, before, {("A", "6:00"): "業務U", ("A", "8:00"): "業務U"}))
    assert after["A", SLOTS[0]][1] == "U" and after["A", SLOTS[8]][1] == "U2"
    assert after["X", SLOTS[0]][1] == "U"
    with pytest.raises(TableError, match="どれか分からない"):
        edit(tmp_path, schema, before, {("A", "12:00"): "業務U"})


def test_review_tells_what_got_better_and_worse(schema, before):
    after = [a for a in before if (a.person_id, a.task_id) != ("B", "T")] + put("B", "T", 0, 1) + put("B", "U", 2, 3)
    r = review(schema, before, after)
    assert r.changes == ["B(総務局) 6:30〜7:00: 業務T → 業務U"] and (r.n_people, r.n_cells) == (1, 2)
    assert r.new == ["業務T 6:30〜7:00: 最低2名に対して1名"] and r.solved == []
    back = review(schema, after, before)
    assert back.solved == ["解消: 業務T 6:30〜7:00: 最低2名に対して1名"] and back.new == []
    empty = [a for a in after if a.person_id != "A"]
    assert "業務T 6:30〜7:00: 最低2名に対して0名 ← 前は1名" in review(schema, after, empty).new
    assert "改善: 業務T 6:30〜7:00: 最低2名に対して1名 ← 前は0名" in review(schema, empty, after).solved


def test_review_finds_every_kind_of_problem(schema, before):
    after = [a for a in before if a.person_id not in "CX"] + put("C", "T", 0) + put("X", "T", 1, 2) \
        + put("X", "U", 8) + put("X", "W", 3) + put("B", "U", *range(20, 40))
    text = review(schema, before, after).text()
    for line in ["C(総務局) 6:00〜6:15: 出勤できない時間に仕事が入っている(理由: 授業)",
                 "業務T 6:00〜6:45: 最大2名に対して3名",
                 "業務T 6:15〜6:45: 総務局の人だけの業務に、X(企画局)が入っている",
                 "業務U 6:00〜7:00: 最低1名に対して0名",
                 "業務U 8:00〜8:15: 業務の時間(6:00〜7:00)の外に、X(企画局)が入っている",
                 "B(総務局): 1時間以上の休みなしに5時間働く(上限4時間)",
                 "業務W: 最大1名", "最低人数の不足: 0 → 4か所"]:
        assert line in text
    assert "変更がとても多い" not in text


def test_problems_cover_every_violation():
    s = generate(1)
    shift, _ = generate_shift(s, steps=0)
    for i, a in enumerate(shift[::7]):  # いろいろな違反を起こす
        a.status, a.task_id = "assigned", s.tasks[i % 5].task_id
    found = find_problems(s, shift)
    assert sum(not p.rest and k[0] != "outside" for k, p in found.items()) == run_hard_checks(s, shift).total


def test_command_line(tmp_path, schema, before, monkeypatch, capsys):
    (tmp_path / "schema.json").write_text(schema.model_dump_json(), encoding="utf-8")
    (tmp_path / "shift.json").write_text(json.dumps([a.model_dump(mode="json") for a in before]), encoding="utf-8")
    write_csv(tmp_path / "s.csv", ShiftTable(schema, before))
    rows = list(csv.reader(open(tmp_path / "s.csv", encoding="utf-8-sig", newline="")))
    rows[2][6] = "欠席"
    argv = ["review", *(str(tmp_path / n) for n in ("schema.json", "shift.json", "s.csv")), "--out",
            str(tmp_path / "new.csv"), "--save-shift", str(tmp_path / "new.json"), "--report", str(tmp_path / "r.txt")]
    monkeypatch.setattr("sys.argv", argv)

    def run():
        with open(tmp_path / "s.csv", "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)
        main()

    with pytest.raises(SystemExit, match="「欠席」"):
        run()
    assert not (tmp_path / "new.csv").exists()  # 読めないときは何も書かない
    rows[2][6] = "不可"
    run()
    assert "業務T 6:00〜6:15: 最低2名に対して1名" in capsys.readouterr().out
    assert "変更: 1人・1コマ" in (tmp_path / "r.txt").read_text(encoding="utf-8")
    after = load_shift(tmp_path / "new.json")
    assert key(read_edited(tmp_path / "new.csv", schema, after)) == key(after)
    with pytest.raises(SystemExit):
        run()
    assert "すでにある" in capsys.readouterr().err
