"""1つの Excel ファイル(.xlsx)に、名簿・全タスク・シフトがシートで入っている年の読み込み。

シートを CSV と同じ形の表(Sheet)にするだけで、列名や中身の解釈は CSV と同じ処理で行う。

CSV と違うのは次の2点。
- シフト表は、人が横・時刻が縦に並んでいてもよい。向きは時刻の並びから判断する
- 希望が、シフト表のセルのメモ(「参加不可: 授業」)と塗りで書かれている年がある。
  その年は、同じシートから希望の表も作る
"""

from __future__ import annotations

import unicodedata
import warnings
from collections.abc import Iterable
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path

from openpyxl import load_workbook

from .source import Issues, Sheet, WishMarks, clean, pad_time

Grid = list[list]
FILL_REASON = "黒塗り"


def cell_text(v) -> str | None:
    if isinstance(v, datetime):
        v = v.time()  # 見出しの 6:00 が、日付付きの時刻に変わっていることがある
    elif isinstance(v, timedelta):
        v = f"{v.seconds // 3600}:{v.seconds // 60 % 60:02d}"
    return None if v is None or not str(v).strip() else str(v)


def sheet_cells(ws) -> Grid:
    """openpyxl のセルの表。結合したセルは、左上のセルで埋める(ほかのセルには値がないため)。"""
    rows = [list(r) for r in ws.iter_rows()]
    for area in ws.merged_cells.ranges:
        for r in range(area.min_row - 1, area.max_row):
            for c in range(area.min_col - 1, area.max_col):
                rows[r][c] = rows[area.min_row - 1][area.min_col - 1]
    return rows


def sheet_rows(ws) -> list[list[str | None]]:
    return [[cell_text(c.value) for c in r] for r in sheet_cells(ws)]


def _n_times(cells: Iterable) -> int:
    return sum(pad_time(cell_text(c.value)) is not None for c in cells)


def _people_down(cells: Grid) -> Grid:
    """人が縦、時刻が横の向きに揃える。"""
    across = max(map(_n_times, cells), default=0)
    down = max(map(_n_times, zip(*cells)), default=0)
    return [list(r) for r in zip(*cells)] if down > across else cells


class Book:
    def __init__(self, path: Path):
        self.path = path
        with warnings.catch_warnings():  # 入力規則など、読まない機能についての警告
            warnings.simplefilter("ignore", UserWarning)
            self.sheets = {ws.title: ws for ws in load_workbook(path, data_only=True).worksheets}

    def find(self, patterns: list[str], label: str, issues: Issues, required: bool = True) -> str | None:
        """パターンに合うシートの名前。1つに決まらなければ issues に書く。"""
        found = self.titles(patterns)
        if len(found) == 1:
            return found[0]
        if found:
            issues.error(f"{self.path.name}: {label}のシートが{len(found)}枚あり、どれを使うか決められない: "
                         + "、".join(found))
        elif required:
            issues.error(f"{self.path.name}: {label}のシートがない。探した名前: {'、'.join(patterns)}。"
                         f"あるシート: {'、'.join(self.sheets)}。名前が違うなら format.yaml の sheets に書く")
        return None

    def titles(self, patterns: Iterable[str]) -> list[str]:
        """パターンに合うシートの名前を全部。"""
        nfc = lambda s: unicodedata.normalize("NFC", s).strip()
        wanted = [nfc(p) for p in patterns]
        return [t for t in self.sheets if any(fnmatchcase(nfc(t), p) for p in wanted)]

    def table(self, title: str) -> Sheet:
        return Sheet(f"{self.path.name} の「{title}」", sheet_rows(self.sheets[title]))

    def shift(self, title: str) -> Sheet:
        cells = _people_down(sheet_cells(self.sheets[title]))
        return Sheet(f"{self.path.name} の「{title}」", [[cell_text(c.value) for c in r] for r in cells])

    def wishes(self, title: str, marks: WishMarks, issues: Issues) -> Sheet:
        """シフト表のメモと塗りから、希望の表を作る。出勤できないコマに理由を書く。"""
        cells = _people_down(sheet_cells(self.sheets[title]))
        head = max(range(len(cells)), key=lambda i: _n_times(cells[i])) if cells else 0
        times = {j for j, c in enumerate(cells[head]) if pad_time(cell_text(c.value))} if cells else set()
        rows, painted = [], 0
        for i, row in enumerate(cells):
            out = [cell_text(c.value) for c in row]
            for j in times if i > head else ():
                reason = _reason(row[j], marks)
                painted += reason == FILL_REASON
                out[j] = reason
            rows.append(out)
        if painted:
            issues.note("メモのない黒塗りのセル。出勤できないとみなす", f"「{title}」 {painted}コマ")
        return Sheet(f"{self.path.name} の「{title}」のメモ", rows, marked=True)


def _reason(cell, marks: WishMarks) -> str | None:
    note = clean(cell.comment.text) if cell.comment else ""
    if word := next((w for w in map(clean, marks.note) if note.startswith(w)), None):
        return note.removeprefix(word).lstrip(": ") or word
    if marks.fill and cell_text(cell.value) is None and cell.fill.fill_type == "solid":
        color = cell.fill.fgColor
        if color.type == "rgb" and str(color.rgb)[-6:].lower() == marks.fill.lstrip("#").lower():
            return FILL_REASON
    return None
