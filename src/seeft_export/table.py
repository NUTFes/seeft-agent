"""できたシフトを、委員が使っている表の形(1行に1人、15分ごとの72列)で書き出す。

- .csv: 元の表と同じ列の並び。スプレッドシートに読み込んで、そのまま使うため
- .xlsx: 見て確認するため。業務の色を付け、業務ごとの人数のシートを足す

内部の形式(Assignment)からの一方通行。採点は書き出す前の形式で行う。表のセルには
業務名しか入らず、同じ名前の業務があると、どちらなのか分からなくなるため。
"""

from __future__ import annotations

import argparse
import csv
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from seeft_eval.context import EvalContext
from seeft_eval.report import load_shift
from seeft_normalize.schema import Assignment, AssignStatus, IntermediateSchema, Person, Task
from seeft_normalize.source import clean

PROFILE = ["名前", "局", "部門", "休憩", "学年", "新入生"]  # 時刻の前に並ぶ列。44th の表に合わせた
PROFILE_WIDTHS = [14, 8, 16, 5, 5, 7]
PEOPLE_SHEET = "シフト"
CELL_WORDS = {"break": "休憩", "standby": "院講待機", "unavailable": "不可"}  # meta にないときの既定
FROM_SHIFT = "シフト本体: "  # 参照シフトから補った不在の理由に付く前置き

FONT = "Yu Gothic"
HEAD = PatternFill("solid", fgColor="D9E2F3")
AWAY = PatternFill("solid", fgColor="BFBFBF")
REST = PatternFill("solid", fgColor="EDEDED")
ACTIVE = PatternFill("solid", fgColor="E2EFDA")
SHORT = PatternFill("solid", fgColor="FF7C80")
UNDECIDED = PatternFill("solid", fgColor="FFD966")
LINE = Border(*[Side(style="thin", color="D9D9D9")] * 4)


def short_time(hhmm: str) -> str:
    return hhmm.removeprefix("0")  # 元の表に合わせて 6:00 と書く


class ShiftTable:
    """1人1行の表の中身。cells[person_id] は、コマ順の (文字, 業務 or None, status)。"""

    def __init__(self, schema: IntermediateSchema, shift: Iterable[Assignment]):
        shift = list(shift)
        self.schema, self.ctx = schema, EvalContext(schema, shift)
        self.words = CELL_WORDS | schema.meta.get("cell_words", {})
        # 不在の理由がこれらと同じだと、表では仕事や休憩に見えてしまう
        self._reserved = {clean(t.name) for t in schema.tasks} | {
            clean(w) for w in (*schema.status_words, self.words["break"], self.words["standby"])}
        by_cell: dict[tuple[str, str], Assignment] = {}
        for a in shift:
            old = by_cell.setdefault((a.person_id, a.slot_id), a)
            if (old.status, old.task_id) != (a.status, a.task_id):
                raise ValueError(f"1つのコマに2つの割り当てがあり、表に書けない: {a.person_id} {a.slot_id}")
        self.cells = {p.person_id: [self._cell(by_cell.get((p.person_id, sid)), p.person_id, sid)
                                    for sid in self.ctx.slots] for p in schema.people}

    def _cell(self, a: Assignment | None, pid: str, sid: str) -> tuple[str, Task | None, AssignStatus]:
        status = a.status if a else AssignStatus.unassigned
        if status == AssignStatus.assigned:
            task = self.ctx.tasks.get(a.task_id)
            name = task.name if task else a.raw  # 参照シフトには、対象外の日の業務もある
            if not name:
                raise ValueError(f"名前の分からない業務: {a.task_id}({pid} {sid})")
            return name, task, status
        if status == AssignStatus.unavailable:
            return self._reason(a, pid, sid), None, status
        return self.words.get(status.value, ""), None, status

    def _reason(self, a: Assignment, pid: str, sid: str) -> str:
        """不在のセルの文字。44th の表と同じく、希望に書かれた理由をそのまま書く。"""
        reason = a.raw or (self.ctx.unavailable.get((pid, sid)) or "").removeprefix(FROM_SHIFT)
        return reason if clean(reason) and clean(reason) not in self._reserved \
            else self.words["unavailable"]

    @property
    def times(self) -> list[str]:
        return [short_time(s.time) for s in self.ctx.slots.values()]

    @property
    def same_names(self) -> list[str]:
        """同じ日に2つ以上ある業務名。表ではどちらなのか区別できない。"""
        used = {t.task_id: t.name for row in self.cells.values() for _, t, _ in row if t}
        return [n for n, k in Counter(used.values()).items() if k > 1]

    def profile(self, p: Person) -> list:
        breaks = sum(status == AssignStatus.break_ for _, _, status in self.cells[p.person_id])
        dept = p.dept_raw if p.dept_raw is not None else "、".join(p.affiliations)
        return [p.name, p.bureau, dept, breaks, p.grade or "", "TRUE" if p.is_rookie else "FALSE"]

    def headcounts(self) -> list[tuple[Task, dict[str, int], set[str]]]:
        """業務ごとの (業務, コマ → 人数, 最低人数に足りないコマ)。開始の早い順。"""
        out = []
        for t in sorted(self.schema.tasks, key=lambda t: (t.start_time or "99", t.end_time or "", t.task_id)):
            active = self.ctx.active_slots(t)
            count = {sid: len(self.ctx.members.get((t.task_id, sid), ())) for sid in self.ctx.slots}
            if t.name in self.schema.status_words or (t.max_staff == 0 and not any(count.values())):
                continue
            # 食事の人数の欄は仮の値なので、足りないかどうかは見ない
            need = 0 if t.task_id in self.ctx.meals else t.min_staff or 0
            out.append((t, {s: n for s, n in count.items() if n or s in active},
                        {s for s in active if count[s] < need}))
        return out


def write_csv(path: str | Path, table: ShiftTable) -> None:
    # BOM 付き。Excel で直接開いても文字化けしない
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["", "", *PROFILE[2:], *table.times])  # 元の表は見出しが2行ある
        w.writerow([*PROFILE, *table.times])
        for p in table.schema.people:
            w.writerow([*table.profile(p), *(text for text, _, _ in table.cells[p.person_id])])


def write_xlsx(path: str | Path, table: ShiftTable, notes: Iterable[str] = ()) -> None:
    """notes があれば、「変更点」のシートに1行ずつ書く。"""
    wb = Workbook()
    scope = table.schema.meta.get("scope", {})
    label = " ".join(filter(None, [table.schema.meta.get("source"), scope.get("day"), scope.get("weather")]))
    _write_people(wb.active, table, label)
    _write_tasks(wb.create_sheet("業務ごとの人数"), table, label)
    if notes:
        ws = wb.create_sheet("変更点")
        ws.column_dimensions["A"].width = 100
        for r, line in enumerate(notes, start=1):
            _put(ws, r, 1, line)
    wb.save(path)


def _put(ws, r: int, c: int, value, fill: PatternFill | None = None, color: str = "000000",
         bold: bool = False, center: bool = False) -> None:
    cell = ws.cell(r, c, value)
    if isinstance(value, str) and value:
        cell.data_type = "s"  # 「=」で始まる名前を数式にしない
    cell.font, cell.border = Font(name=FONT, size=9, color=color, bold=bold), LINE
    cell.alignment = Alignment(vertical="center", horizontal="center" if center else None)
    if fill:
        cell.fill = fill


def _finish(ws, header: int, widths: list[int], slot_width: float, n_slots: int, freeze: int) -> None:
    """列幅・見出しの固定・印刷の設定。見出しは header 行目、freeze 列目より左を固定する。"""
    for c, width in enumerate([*widths, *[slot_width] * n_slots], start=1):
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.freeze_panes = ws.cell(header + 1, freeze)
    ws.auto_filter.ref = f"A{header}:{get_column_letter(len(widths) + n_slots)}{max(ws.max_row, header)}"
    ws.print_title_rows, ws.print_title_cols = f"{header}:{header}", "A:A"
    ws.page_setup.orientation, ws.page_setup.paperSize = "landscape", ws.PAPERSIZE_A3
    ws.page_setup.fitToHeight, ws.sheet_properties.pageSetUpPr.fitToPage = 0, True


def _on(color: str) -> str:
    """背景色の上で読める文字の色。"""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "000000" if 0.299 * r + 0.587 * g + 0.114 * b > 140 else "FFFFFF"


def _write_people(ws, table: ShiftTable, label: str) -> None:
    ws.title = PEOPLE_SHEET
    ws["A1"] = label
    ws["A1"].font = Font(name=FONT, bold=True, size=12)
    header = [*PROFILE, *table.times]
    for c, name in enumerate(header, start=1):
        _put(ws, 2, c, name, HEAD, bold=True)
    fills = {t.color: PatternFill("solid", fgColor=t.color[1:].upper())
             for t in table.schema.tasks if t.color}
    for r, p in enumerate(table.schema.people, start=3):
        for c, value in enumerate(table.profile(p), start=1):
            _put(ws, r, c, value)
        for c, (text, task, status) in enumerate(table.cells[p.person_id], start=len(PROFILE) + 1):
            if task and task.color:
                _put(ws, r, c, text, fills[task.color], _on(task.color))
            else:
                _put(ws, r, c, text or None, {AssignStatus.unavailable: AWAY, AssignStatus.break_: REST,
                                              AssignStatus.standby: REST}.get(status))
    _finish(ws, 2, PROFILE_WIDTHS, 9, len(table.times), freeze=2)


def _unsure(t: Task, undecided: set[str]) -> bool:
    return t.staff_from_past or t.task_id in undecided


def _write_tasks(ws, table: ShiftTable, label: str) -> None:
    rows = table.headcounts()
    short = sum(len(s) for _, _, s in rows)
    undecided = table.ctx.undecided
    ws["A1"] = f"{label} 業務ごとの人数" if label else "業務ごとの人数"
    ws["A1"].font = Font(name=FONT, bold=True, size=12)
    ws["A2"] = (f"赤 = 最低人数に足りない({short}か所)。緑 = 業務の時間。"
                f"黄 = 人数が未定か、過去の実績を使った仮の人数({sum(_unsure(t, undecided) for t, _, _ in rows)}件。確認が必要)。"
                "書き出した時点の人数で、「シフト」のシートを直しても変わらない。")
    ws["A2"].font = Font(name=FONT, size=9)
    columns = ["業務", "管轄", "時間", "最低", "適性", "最大", "赤の数"]
    for c, name in enumerate([*columns, *table.times], start=1):
        _put(ws, 3, c, name, HEAD, bold=True)
    for r, (t, count, lacking) in enumerate(rows, start=4):
        when = f"{short_time(t.start_time or '?')}〜{short_time(t.end_time or '?')}"
        staff = (["全員", None, None] if t.task_id in table.ctx.meals else
                 ["未定", None, None] if t.task_id in undecided else
                 [t.min_staff, f"仮 {t.opt_staff}" if t.staff_from_past else t.opt_staff, t.max_staff])
        unsure = _unsure(t, undecided)
        for c, value in enumerate([t.name, t.owner_bureau, when, *staff, len(lacking) or None], start=1):
            _put(ws, r, c, value, SHORT if c == len(columns) and lacking else
                 UNDECIDED if unsure and c < len(columns) else None)
        active = set(table.ctx.active_slots(t))
        for c, sid in enumerate(table.ctx.slots, start=len(columns) + 1):
            _put(ws, r, c, count.get(sid), SHORT if sid in lacking else
                 (UNDECIDED if unsure else ACTIVE) if sid in active else None,
                 center=True)
    _finish(ws, 3, [34, 9, 13, 5, 5, 5, 7], 5.5, len(table.times), freeze=2)


WRITERS = {".csv": write_csv, ".xlsx": write_xlsx}


def add_out_argument(ap: argparse.ArgumentParser, required: bool = True) -> None:
    ap.add_argument("--out", required=required, nargs="+",
                    help="表の書き出し先。.xlsx か .csv(両方並べてもよい)")


def check_new_files(ap: argparse.ArgumentParser, tables: Iterable, others: Iterable = ()) -> None:
    """書き始める前に、書き出し先を確かめる。"""
    for path in map(Path, tables):
        if path.suffix.lower() not in WRITERS:
            ap.error(f"{path}: .xlsx か .csv にする")
    for path in map(Path, filter(None, [*tables, *others])):
        if path.exists():
            ap.error(f"{path} がすでにある。手で直したものかもしれないので上書きしない")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="シフトを作るのに使った中間スキーマ JSON")
    ap.add_argument("shift", help="シフトの JSON")
    add_out_argument(ap)
    args = ap.parse_args()
    check_new_files(ap, args.out)

    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    table = ShiftTable(schema, load_shift(args.shift))
    for path in map(Path, args.out):
        WRITERS[path.suffix.lower()](path, table)
        print(f"✓ wrote {path}")
    if table.same_names:
        print("  同じ名前の業務が2つ以上あり、表では区別できない: " + "、".join(table.same_names))


if __name__ == "__main__":
    main()
