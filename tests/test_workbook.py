"""1つの .xlsx にまとまっている年(45th の形)を読めるか。名前・業務・希望はすべて架空。"""

from collections import Counter

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill

from seeft_diagnose.diagnose import diagnose
from seeft_eval.hard_checks import build_hard_constraints, run_hard_checks
from seeft_method_b.run import generate_shift, main
from seeft_normalize.pipeline import build_schema
from seeft_normalize.source import Issues, SourceError, WishMarks, load_format
from seeft_normalize.workbook import Book

FILE = "45th_シフト _ver1.xlsx"
TIMES = [f"{h}:{m:02d}" for h in range(6, 24) for m in (0, 15, 30, 45)]
NAMES = ["架空 一郎", "架空 二郎", "架空 三郎", "架空 四郎", "架空 五郎"]
ROSTER = [
    ["名前", "局", "部門", "役職", "学年", "メールアドレス", "学籍番号"],
    ["架空 一郎", "渉外局", "", "渉外局長", "B3", "ichiro@example.com", "99990001"],
    ["架空 二郎", "渉外局, 情報局", "", "", "B2", "jiro@example.com", "99990002"],
    ["架空 三郎", "情報局", "", "", "B1", "saburo@example.com", "99990003"],
    ["架空 四郎", "執行部", "", "絶対的な委員長", "B4", "shiro@example.com", "99990004"],
    ["架空 五郎", "情報局", "", "元委員長", "M1", "goro@example.com", "99990005"]]
TASK_HEAD = ["シフト名", "日付", "天気", "開始時間", "終了時間", "管轄局", "レベル", "最低人数", "適性人数", "最大人数", "色"]


def task(name, day="1日目", start="9:00", end="10:00", owner="渉外局", n=1, weather="", level="レベル1", color=""):
    return [name, day, weather, start, end, owner, level, n, n, n, color]


TASKS = [task("受付"), task("機材", owner="情報局", level="レベル3")]


def write(folder, tasks=TASKS, roster=ROSTER, cells=None, notes=None, black=(), across=True,
          shift="1日目_晴れ", name=FILE, extra=(), depts=None):
    """cells・notes は {(名前, 時刻): 文字}、black は (名前, 時刻) の一覧。across は人が横に並ぶ向き。

    depts は {シート名: {名前: 部門}}。シフト表のほうにだけ書かれた部門。
    """
    wb = Workbook()
    wb.active.title = "名簿"
    for r in roster:
        wb["名簿"].append(r)
    ws = wb.create_sheet("タスク一覧")
    for r in [["タスクの一覧"], [], TASK_HEAD, *tasks]:
        ws.append(r)
    if shift:
        ws = wb.create_sheet(shift)
        at = lambda who, when: (ws.cell(TIMES.index(when) + 11, NAMES.index(who) + 3) if across
                                else ws.cell(NAMES.index(who) + 4, TIMES.index(when) + 5))
        ws.cell(3, 2, "名前")
        for i, n in enumerate(NAMES):
            ws.cell(*((3, i + 3) if across else (i + 4, 2)), n)
        for i, t in enumerate(TIMES):
            ws.cell(*((i + 11, 2) if across else (3, i + 5)), t)
        for key, v in (cells or {}).items():
            at(*key).value = v
        for key, v in (notes or {}).items():
            at(*key).comment = Comment(v, "架空")
        for key in black:
            at(*key).fill = PatternFill("solid", fgColor="FF000000")
    for title in extra:
        wb.create_sheet(title)
    for title, said in (depts or {}).items():
        if title not in wb.sheetnames:
            ws = wb.create_sheet(title)
            ws.append([])
            ws.append([None, "名前", *NAMES])
            for t in TIMES:
                ws.append([None, t])
        ws, row = wb[title], next(i for i in range(1, 9) if wb[title].cell(i, 2).value == "名前")
        ws.insert_rows(row + 1)
        for i, n in enumerate(["部門", *(said.get(n) for n in NAMES)]):
            ws.cell(row + 1, i + 2, n)
    wb.save(folder / name)
    return folder


def read(folder, day="1日目", weather="晴れ", **fmt):
    issues = Issues()
    f = load_format(folder, edition=45).model_copy(update=fmt)
    s = build_schema(folder, day, weather, f, issues)
    return s, "\n".join(issues.warnings)


def errors(folder, *args):
    with pytest.raises(SourceError) as e:
        read(folder, *args)
    return "\n".join(e.value.errors)


def away(s):
    """{(名前, 時刻): 理由}"""
    name = {p.person_id: p.name for p in s.people}
    time = {x.slot_id: x.time for x in s.slots}
    return {(name[a.person_id], time[a.slot_id].lstrip("0")): a.reason for a in s.availability if not a.available}


@pytest.mark.parametrize("across", [True, False])
def test_reads_wishes_and_shift_in_either_direction(tmp_path, across):
    write(tmp_path, across=across,
          cells={("架空 一郎", "9:00"): "受付", ("架空 三郎", "9:00"): "機材"},
          notes={("架空 二郎", "9:00"): "参加不可: 授業", ("架空 二郎", "9:15"): "参加不可：\n就寝",
                 ("架空 三郎", "12:00"): "机を忘れずに"},
          black=[("架空 二郎", "9:00"), ("架空 一郎", "20:00")])
    s, warnings = read(tmp_path)
    assert s.meta["source"] == "45th"
    # 参加不可でないメモは希望ではない。就寝も、参加不可と書かれていれば出勤できない
    assert away(s) == {("架空 二郎", "9:00"): "授業", ("架空 二郎", "9:15"): "就寝", ("架空 一郎", "20:00"): "黒塗り"}
    assert Counter(a.status.value for a in s.assignments)["assigned"] == 2
    assert "メモのない黒塗りのセル" in warnings and "1コマ" in warnings
    assert len(s.availability) == len(NAMES) * 72


def test_a_painted_cell_with_work_is_not_a_wish(tmp_path):
    write(tmp_path, cells={("架空 一郎", "9:00"): "受付"}, black=[("架空 一郎", "9:00")])
    assert away(read(tmp_path)[0]) == {}


def test_unfilled_shift_means_there_is_no_finished_shift(tmp_path):
    s, warnings = read(write(tmp_path, notes={("架空 一郎", "9:00"): "参加不可"}))
    assert s.assignments == [] and "組み終わったシフトがない" in warnings
    assert away(s) == {("架空 一郎", "9:00"): "参加不可"}


def test_private_columns_are_not_in_the_output(tmp_path):
    s, _ = read(write(tmp_path))
    text = s.model_dump_json()
    assert "example.com" not in text and "9999" not in text


def test_absence_known_beforehand_and_on_the_day(tmp_path):
    """飛翔(海外実務)は組む前から分かる。体調不良は当日まで分からないので、出勤できるとみなす。"""
    write(tmp_path, cells={**{("架空 一郎", t): "飛翔" for t in TIMES[:20]},
                           **{("架空 三郎", t): "体調不良" for t in TIMES[:20]},
                           ("架空 二郎", "9:00"): "受付"})
    s, warnings = read(tmp_path)
    who = Counter(name for name, _ in away(s))
    assert who == {"架空 一郎": 72}  # 1日を通して仕事がないので、空欄の時間もいない
    assert "当日の欠席" in warnings and "1人" in warnings


@pytest.mark.parametrize("sign", [dict(cells={("架空 一郎", "9:00"): "おそらく飛翔"}), dict(notes={("架空 一郎", "9:00"): "参加不可: 海外実務"})])
def test_person_abroad_is_away_all_day(tmp_path, sign):
    """食事や片付けをまとめて書き込むと、不在の印が消える。1コマでも残っていれば終日不在とみなす。"""
    sign.setdefault("cells", {})
    sign["cells"] |= {("架空 一郎", "17:00"): "受付", ("架空 一郎", "18:00"): "休憩", ("架空 三郎", "9:00"): "機材"}
    s, warnings = read(write(tmp_path, **sign))
    assert Counter(name for name, _ in away(s)) == {"架空 一郎": 72}
    mine = [a for a in s.assignments if a.person_id == "P001"]
    assert {a.status.value for a in mine} == {"unavailable"} and not any(a.task_id for a in mine)
    assert "1人(シフトに書かれていた業務1コマは" in warnings


def test_other_absences_do_not_spread_to_the_whole_day(tmp_path):
    s, _ = read(write(tmp_path, cells={("架空 一郎", "17:00"): "受付"}, notes={("架空 一郎", "9:00"): "参加不可: 授業"}))
    assert away(s) == {("架空 一郎", "9:00"): "授業"}


def test_departments_are_taken_from_the_shift_when_the_roster_has_none(tmp_path):
    """日によって違えば、多いほう。名簿にある人は、名簿のまま。"""
    roster = [r[:] for r in ROSTER]
    roster[2][2], roster[3][2] = "名簿の部門", "未所属"
    s, warnings = read(write(tmp_path, roster=roster, depts={
        "1日目_晴れ": {"架空 一郎": "こわれた名前", "架空 二郎": "別の部門"},
        "準備日": {"架空 一郎": "縁日, 総務・財務窓口部門", "架空 三郎": "ビンゴ"},
        "2日目_雨": {"架空 一郎": "縁日, 総務・財務窓口部門"}}))
    assert [p.affiliations for p in s.people] == [["縁日", "総務・財務窓口部門"], ["名簿の部門"], ["ビンゴ"], [], []]
    assert "シフト表の部門で補った人" in warnings and "渉外局 1人、情報局 1人" in warnings


def test_task_detail_is_read_but_a_day_name_is_not(tmp_path):
    head = [*TASK_HEAD, "備考", "タスク内容"]
    rows = [head, [*task("受付"), "車必須", "架空部門で構成"], [*task("機材"), "", "1日目、2日目"]]
    wb = load_workbook(write(tmp_path) / FILE)
    ws = wb["タスク一覧"]
    ws.delete_rows(1, ws.max_row)
    for r in rows:
        ws.append(r)
    wb.save(tmp_path / FILE)
    s, _ = read(tmp_path)
    assert [(t.detail_raw, t.notes) for t in s.tasks] == [("架空部門で構成", "車必須 / 架空部門で構成"), (None, "")]


def test_file_name_with_another_day_does_not_matter(tmp_path):
    write(tmp_path, name="45th_シフト_準備日まで確認済み.xlsx", notes={("架空 一郎", "9:00"): "参加不可: 授業"})
    assert away(read(tmp_path)[0]) == {("架空 一郎", "9:00"): "授業"}


# ---- シート ------------------------------------------------------------------

def test_weather_chooses_the_sheet(tmp_path):
    write(tmp_path, shift="1日目_雨", notes={("架空 一郎", "9:00"): "参加不可: 授業"})
    assert away(read(tmp_path, weather="雨")[0]) == {("架空 一郎", "9:00"): "授業"}
    # 希望もシフト表にあるので、その天気のシートがなければ組めない
    text = errors(tmp_path)
    assert "1日目のシフトのシートがない" in text and "1日目_雨" in text


@pytest.mark.parametrize("pattern", ["1日目_{weather}", "1日目_*"])
def test_rainy_day_takes_only_absences_from_the_sunny_sheet(tmp_path, pattern):
    """希望が CSV にある年。割り当てと当日の欠席は引き継がない。"""
    write(tmp_path, cells={("架空 一郎", "9:00"): "受付", ("架空 一郎", "10:00"): "来れない",
                           ("架空 三郎", "9:00"): "体調不良"})
    (tmp_path / "45th_シフト希望_1日目.csv").write_text(
        "\n".join(",".join(r) for r in [["名前", *TIMES], *([n, *[""] * len(TIMES)] for n in NAMES)]),
        encoding="utf-8")
    fmt = load_format(tmp_path, edition=45)
    s, warnings = read(tmp_path, weather="雨", wishes_in_shift=WishMarks(note=[], fill=""),
                       sheets=fmt.sheets.model_copy(update={"shift": {"1日目": [pattern]}}))
    assert s.assignments == [] and "不在だけを引き継ぐ" in warnings
    assert away(s) == {("架空 一郎", "10:00"): "シフト本体: 来れない"}


def test_missing_sheets_are_listed_at_once(tmp_path):
    wb = Workbook()
    wb.active.title = "メンバー"
    wb.save(tmp_path / FILE)
    text = errors(tmp_path)
    assert all(f"{x}のシートがない" in text for x in ["名簿", "全タスク", "1日目のシフト"])
    assert "あるシート: メンバー" in text


def test_two_candidates_stop(tmp_path):
    write(tmp_path, extra=["名簿(旧)"])
    (tmp_path / "format.yaml").write_text("sheets: {roster: ['名簿*']}", encoding="utf-8")
    assert "名簿のシートが2枚あり" in errors(tmp_path)
    write(tmp_path, name="45th_シフト_ver2.xlsx")
    assert "Excelのファイルが2つあり" in errors(tmp_path)


def test_merged_cells_are_filled(tmp_path):
    write(tmp_path, cells={("架空 一郎", "9:00"): "受付"})
    wb = load_workbook(tmp_path / FILE)
    wb["1日目_晴れ"].merge_cells(start_row=23, end_row=26, start_column=3, end_column=3)
    wb.save(tmp_path / FILE)
    row = Book(tmp_path / FILE).shift("1日目_晴れ").rows[2]
    assert row[22:26] == ["受付"] * 4


# ---- 業務 --------------------------------------------------------------------

def test_task_on_two_days_is_split(tmp_path):
    write(tmp_path, tasks=[task("受付", day="1日目, 2日目"), task("片付け", day="2日目")])
    s, _ = read(tmp_path)
    assert [(t.name, t.day) for t in s.tasks] == [("受付", "1日目")]
    write(tmp_path, tasks=[task("受付", day="1日目, 9/14")])
    assert "9/14(受付)" in errors(tmp_path)


def test_undated_task_is_for_every_day_unless_the_day_has_its_own(tmp_path):
    write(tmp_path, tasks=[task("見回り", day=""), task("受付", day="", n=5), task("受付")])
    s, warnings = read(tmp_path)
    assert [(t.name, t.min_staff) for t in s.tasks] == [("見回り", 1), ("受付", 1)]
    assert "日付が空欄の業務" in warnings


def test_same_row_twice_is_one_task_but_same_name_is_not(tmp_path):
    """まとめないと、必要な人数が2倍になる。"""
    write(tmp_path, tasks=[task("受付", color="#ff0000"), task("受付", color="#00ff00"),
                           task("受付", start="13:00", end="14:00")],
          cells={("架空 一郎", "9:00"): "受付", ("架空 一郎", "13:00"): "受付"})
    s, warnings = read(tmp_path)
    assert [(t.task_id, t.start_time) for t in s.tasks] == [("T001", "09:00"), ("T003", "13:00")]
    assert "同じ内容の業務が2行ある" in warnings and "別々のタスクとして扱う" in warnings
    assert [a.task_id for a in s.assignments if a.task_id] == ["T001", "T003"]


def test_task_past_midnight_ends_with_the_day(tmp_path):
    s, warnings = read(write(tmp_path, tasks=[task("夜警", start="22:00", end="2:00")]))
    assert s.tasks[0].end_time == "24:00" and "翌日まで続く業務" in warnings


# ---- 人 ----------------------------------------------------------------------

def test_roles(tmp_path):
    s, _ = read(write(tmp_path))
    lead = {p.name: p.is_current_lead for p in s.people}
    assert lead == {"架空 一郎": True, "架空 二郎": False, "架空 三郎": False, "架空 四郎": True, "架空 五郎": False}


def test_person_in_two_bureaus_may_do_the_work_of_either(tmp_path):
    """兼任の人は、レベル3(担当局の人だけ)の業務に、どちらの局のものでも入れる。"""
    write(tmp_path, cells={("架空 二郎", "9:00"): "機材", ("架空 一郎", "9:15"): "機材"})
    s, warnings = read(tmp_path)
    assert s.bureaus == {"渉外局", "情報局", "執行部"}
    assert "どの局の業務にも入れるとみなす(1件): 1人" in warnings
    # 局の違う一郎だけが違反になる
    found = run_hard_checks(s, s.assignments, build_hard_constraints(s)).violations
    assert {v.slot_id for v in found if v.type == "level_fit"} == {"1日目_13"}
    assert s.meta["capacity_by_bureau"] == {"渉外局": 2, "情報局": 3, "執行部": 1, "_ALL_": 5}

    first, warnings = read(tmp_path, multi_bureau="first")
    assert first.people[1].bureau == "渉外局" and "最初の局の人とみなす" in warnings


def test_bureau_known_only_from_two_bureau_people_is_not_reported_as_unknown(tmp_path, monkeypatch, capsys):
    """兼任の人しかいない局の業務を「誰も割り当てられない」と知らせない。"""
    roster = [r if r[1] != "情報局" else [r[0], "執行部", *r[2:]] for r in ROSTER]
    s, _ = read(write(tmp_path, roster=roster))
    (tmp_path / "s.json").write_text(s.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["run", str(tmp_path / "s.json"), "--out", str(tmp_path / "o.json"), "--steps", "0"])
    main()
    assert "管轄局が名簿にない" not in capsys.readouterr().out


def test_method_b_uses_people_in_two_bureaus(tmp_path):
    """情報局の人がほかにいないときに、兼任の人がレベル3の業務に入る。"""
    notes = {(n, t): "参加不可: 授業" for n in ("架空 三郎", "架空 五郎") for t in TIMES}
    s, _ = read(write(tmp_path, notes=notes))
    diagnose(s)
    shift, _ = generate_shift(s, steps=0)
    assert {a.person_id for a in shift if a.task_id == "T002"} == {"P002"}
