"""AVAILABILITY 正規化: 希望19ファイル → Availability[]。

DESIGN.md「AVAILABILITYのデフォルト」「希望ファイルの集計行による委員データ消失の補完」準拠。

ルール(本プロジェクトで確定):
- 集計行の除外: 「全セルが数字のみの行＝集計行」を構造判定で除外(名前文字列に依存しない)
- 就寝: 8時以降に集合が入るため、就寝は遅刻でない限り出勤を意味する。
  不在理由に数えず available 扱い
- それ以外の自由記述セル(授業/参加不可/バイト等): unavailable + reason 保持
- 希望列にない 22:00–23:45 の8コマ: 全員 available(黒塗り方式=申告なしは制約なし)
- 希望の消失: 44th では集計行に委員の名前が付き、本人の希望が消えた例がある。
  44th検証データに限り、シフト本体の割当(不可/空欄)から逆生成して補完する。
  対象者は実名なのでコードに書かず、呼び出し側から backfill_names で渡す

person_id への対応は name(全角空白→半角で正規化) で名寄せする。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path

import pandas as pd

from .schema import AssignStatus, Availability
from .slots import N_SLOTS, TIME_TO_INDEX
from .source import Issues, SourceFormat, clean, match_names, name_key, read_table, time_columns

NIGHT = TIME_TO_INDEX["22:00"]
# 「出勤できる」の意味で書かれやすい語。不在と読むと希望が逆になる
_AFFIRMATIVE = {"○", "〇", "◯", "◎", "OK", "ok", "Ok", "可", "可能", "出勤可", "参加可", "出れる",
                "出られる", "TRUE", "はい"}


def _is_agg_row(cells: list) -> bool:
    """全セルが数字のみ(非空が1つ以上あり、全部数字)なら集計行。"""
    nonempty = [str(x).strip() for x in cells if pd.notna(x) and str(x).strip()]
    return bool(nonempty) and all(re.fullmatch(r"\d+", x) for x in nonempty)


def _day_of_file(path: Path, days: list[str]) -> str | None:
    # 長い名前から見る。「準備日」が別の日の名前の一部でも取り違えないため
    name = unicodedata.normalize("NFC", path.name)
    return next((d for d in sorted(days, key=len, reverse=True) if d in name), None)


def normalize_availability(
    wish_files: list[Path],
    people,
    day: str,
    fmt: SourceFormat,
    issues: Issues,
    backfill_names: list[str] | None = None,
    backfill_shift_csv: Path | None = None,
) -> list[Availability]:
    """その日の希望ファイル群から AVAILABILITY を構築。

    backfill_names: 希望が消失しており、シフト本体から補完する人の名前。
    backfill_shift_csv: 補完に使うシフト本体CSV(同じ日のもの)。
    """
    # person_id -> {idx: (available, reason)}
    table: dict[str, dict[int, tuple[bool, str | None]]] = {}

    of_day = []
    for f in wish_files:
        # シフト表のメモから作った希望は、その日のシートのもの
        d = day if getattr(f, "marked", False) else _day_of_file(f, fmt.days)
        if d is None:
            issues.error(f"{f.name}: 何日目の希望か、ファイル名から分からない"
                         f"(知っている日: {'・'.join(fmt.days)})")
        elif d == day:
            of_day.append(f)
    if wish_files and not of_day:
        issues.error(f"「{day}」の希望ファイルがない(ほかの日の希望は{len(wish_files)}ファイルある)")

    for f in of_day:
        df = read_table(f, "grid", fmt, issues)
        if df is None:
            continue
        cols = time_columns(df)
        # 集計行の除外(名前が付いた集計行もここで落ちる)
        df = df[[not _is_agg_row(row) for row in df[list(cols)].itertuples(index=False)]]
        if uncovered := [t for t, i in TIME_TO_INDEX.items()
                         if i < NIGHT and i not in cols.values()]:
            issues.note("希望の列がない時間帯がある。全員が出勤できるとみなす",
                        f"{uncovered[0]}〜{uncovered[-1]}のうち{len(uncovered)}コマ({f.name})")
        filled = 0
        for pid, row in zip(match_names(df, people, f, issues), df.to_dict("records")):
            if pid is None:
                continue
            slots = table.setdefault(pid, {})
            old = {idx: available for idx, (available, _) in slots.items()}
            for c, idx in cols.items():
                cell = str(row[c] or "").strip()
                if not cell:
                    slots[idx] = (True, None)
                elif fmt.words.says_present(cell):
                    word = next((w for w in fmt.words.present if w in cell), cell)
                    slots[idx] = (True, f"{word}(出勤可)")
                else:
                    filled += 1
                    slots[idx] = (False, cell)
                    if getattr(f, "marked", False):
                        continue
                    if fmt.words.is_mixed(cell):
                        issues.note("希望に、出勤できる語とできない語の両方がある。出勤できないと読むので確認する",
                                    f"{clean(cell)}({f.name})")
                    if clean(cell) in _AFFIRMATIVE and cell not in fmt.words.absent:
                        issues.error(
                            f"{f.name}: 希望に「{cell}」がある。空欄以外は出勤できないと読むので、"
                            "逆の意味になるおそれがある。出勤できる印なら format.yaml の words.present、"
                            "不在の印なら words.absent に書く")
            if clash := sum(slots[i][0] != was for i, was in old.items()):
                issues.note("希望が2行以上あり、内容が違う人。後の行を使う。どちらが正しいか確認する",
                            f"{clean(row['name'])} {clash}コマ({f.name})")
        if (total := len(df) * len(cols)) and filled / total > 0.5:
            issues.note("希望の半分以上が「出勤できない」。空欄 = 出勤できる、で合っているか確認する",
                        f"{f.name}: {filled / total:.0%}")

    # ---- 希望が消失した人の補完(過去年の検証データ限定) ----
    if backfill_shift_csv and backfill_names:
        by_name = {name_key(p.name): p.person_id for p in people}
        shift = read_table(backfill_shift_csv, "grid", fmt, Issues())  # 問題は本体の読み込みで報告する
        for name in map(name_key, backfill_names):
            pid = by_name.get(name)
            if pid and pid not in table and shift is not None:
                table[pid] = _backfill_from_shift(name, shift)

    # ---- 72コマへ展開。希望列にない時間帯は available デフォルト ----
    out: list[Availability] = []
    for pid, slots in table.items():
        for idx in range(N_SLOTS):
            avail, reason = slots.get(
                idx, (True, "深夜帯(希望列なし)" if idx >= NIGHT else "希望列なし"))
            out.append(Availability(person_id=pid, slot_id=f"{day}_{idx:02d}",
                                    available=avail, reason=reason))
    return out


def apply_shift_absences(availability: list[Availability], assignments,
                         on_day: Iterable[str] = ()) -> int:
    """シフト本体にしか書かれていない不在を availability に反映し、変えたコマ数を返す。

    希望は空欄(出勤可)のまま、シフト本体に「海外逃亡中」「サッカーしにいく」等と
    書かれている人がいる。組み方ではなく条件なので、方式への入力にも必要になる。
    1日を通して仕事・休憩・待機がなく不在だけの人は、空欄のコマも含めて不参加とみなす。
    on_day(体調不良など)は当日の欠席で、組む時点では分からないので反映しない。
    44th・45thの検証データ限定。実運用では希望データに揃っている前提とする。
    """
    on_day = set(map(clean, on_day))
    absent: dict[tuple[str, str], str | None] = {}
    statuses: dict[str, set[str]] = {}
    for a in assignments:
        if a.status == AssignStatus.unavailable and clean(a.raw) in on_day:
            continue
        statuses.setdefault(a.person_id, set()).add(a.status.value)
        if a.status == AssignStatus.unavailable:
            absent[a.person_id, a.slot_id] = a.raw
    away = {pid for pid, s in statuses.items()
            if "unavailable" in s and s <= {"unavailable", "unassigned"}}
    changed = 0
    for v in availability:
        cell = (v.person_id, v.slot_id)
        if v.available and (cell in absent or v.person_id in away):
            v.available = False
            v.reason = f"シフト本体: {absent.get(cell) or '不参加'}"
            changed += 1
    return changed


def apply_all_day_absences(availability: list[Availability], assignments,
                           words: Iterable[str]) -> tuple[int, int]:
    """海外にいる人などを終日不在にする。(人数, 外した業務のコマ数)

    食事や片付けは、全員のセルにまとめて書き込まれることがある。そのとき不在の印が消えるので、
    1コマでも words の語があれば、残りのコマも来られないとみなし、書かれた業務は入っていないものとする。
    """
    words = [w for w in map(clean, words) if w]
    gone: dict[str, str] = {}
    for x in [*availability, *assignments]:
        said = (None if x.available else x.reason) if isinstance(x, Availability) else (
            x.raw if x.status == AssignStatus.unavailable else None)
        if word := next((w for w in words if w in clean(said)), None):
            gone.setdefault(x.person_id, word)
    for v in availability:
        if v.available and v.person_id in gone:
            v.available, v.reason = False, f"終日不在: {gone[v.person_id]}"
    dropped = 0
    for a in assignments:
        if a.person_id in gone and a.status != AssignStatus.unavailable:
            dropped += a.status == AssignStatus.assigned
            a.status, a.task_id = AssignStatus.unavailable, None
    return len(gone), dropped


def _backfill_from_shift(name: str, shift: pd.DataFrame) -> dict[int, tuple[bool, str | None]]:
    """希望が消失した人の availability を、シフト本体の割当から逆生成する。

    シフト本体で「不可」= unavailable、それ以外 = available とする。
    """
    rows = shift[shift["name"].map(name_key) == name]
    if len(rows) == 0:
        return {idx: (True, "シフト本体から補完(本体欠落)") for idx in range(N_SLOTS)}
    cells = rows.iloc[0]
    res: dict[int, tuple[bool, str | None]] = {}
    for time, idx in TIME_TO_INDEX.items():
        if clean(cells.get(time)) == "不可":
            res[idx] = (False, "シフト本体から補完(不可)")
        else:
            res[idx] = (True, "シフト本体から補完(不可以外)")
    return res
