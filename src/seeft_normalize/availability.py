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

import glob
import os
import re

import pandas as pd

from .schema import AssignStatus, Availability
from .slots import TIME_TO_INDEX, N_SLOTS


def _norm_name(v) -> str:
    if v is None or pd.isna(v):
        return ""
    return re.sub(r"\s+", " ", str(v).replace("\u3000", " ")).strip()


def _pad_time(c) -> str:
    """列名の時刻を HH:MM ゼロ埋めに正規化(6:00→06:00)。"""
    s = str(c).strip()
    if ":" not in s:
        return s
    h, m = s.split(":")
    return f"{int(h):02d}:{int(m):02d}"


def _is_agg_row(cells: list) -> bool:
    """全セルが数字のみ(非空が1つ以上あり、全部数字)なら集計行。"""
    nonempty = [str(x).strip() for x in cells if pd.notna(x) and str(x).strip()]
    return bool(nonempty) and all(re.fullmatch(r"\d+", x) for x in nonempty)


def _day_from_filename(path: str) -> str:
    base = os.path.basename(path)
    for key, day in [("準備日", "準備日"), ("1日目", "1日目"),
                     ("2日目", "2日目"), ("片付け日", "片付け日"),
                     ("準々備日", "準々備日")]:
        if key in base:
            return day
    return "unknown"


def _name_to_pid(people) -> dict[str, str]:
    return {_norm_name(p.name): p.person_id for p in people}


def normalize_availability(
    pref_glob: str,
    people,
    day_filter: str | None = None,
    backfill_names: list[str] | None = None,
    backfill_shift_csv: str | None = None,
) -> list[Availability]:
    """希望ファイル群から AVAILABILITY を構築。

    day_filter: 指定するとその日のファイルのみ処理(PoCは1日分スコープ)。
    backfill_names: 希望が消失しており、シフト本体から補完する人の名前。
    backfill_shift_csv: 補完に使うシフト本体CSV(day_filter の日のもの)。
    """
    name2pid = _name_to_pid(people)
    # (pid, day) -> {idx: (available, reason)}
    table: dict[tuple[str, str], dict[int, tuple[bool, str | None]]] = {}

    files = sorted(glob.glob(pref_glob))
    for f in files:
        day = _day_from_filename(f)
        if day_filter and day != day_filter:
            continue
        df = pd.read_csv(f, skiprows=1, dtype=str)
        time_cols = [c for c in df.columns if re.match(r"^\d+:\d{2}$", str(c))]

        for _, row in df.iterrows():
            cells = [row[c] for c in time_cols]
            if _is_agg_row(cells):
                continue  # 集計行除外(名前が付いた集計行もここで落ちる)
            pid = name2pid.get(_norm_name(row.get("名前")))
            if pid is None:
                continue
            slots = table.setdefault((pid, day), {})
            for c in time_cols:
                idx = TIME_TO_INDEX.get(_pad_time(c))
                if idx is None:
                    continue
                raw = row[c]
                if pd.isna(raw) or not str(raw).strip():
                    slots[idx] = (True, None)
                elif "就寝" in str(raw):
                    slots[idx] = (True, "就寝(出勤可)")
                else:
                    slots[idx] = (False, str(raw).strip())

    # ---- 希望が消失した人の補完(44th検証データ限定) ----
    if backfill_shift_csv and day_filter:
        for name in map(_norm_name, backfill_names or []):
            pid = name2pid.get(name)
            if pid and (pid, day_filter) not in table:
                table[(pid, day_filter)] = _backfill_from_shift(name, backfill_shift_csv)

    # ---- 72コマへ展開。希望列にない深夜帯(22:00–23:45)は available デフォルト ----
    out: list[Availability] = []
    for (pid, day), slots in table.items():
        for idx in range(N_SLOTS):
            if idx in slots:
                avail, reason = slots[idx]
            else:
                avail, reason = True, "深夜帯(希望列なし)"
            out.append(Availability(person_id=pid, slot_id=f"{day}_{idx:02d}",
                                    available=avail, reason=reason))
    return out


def apply_shift_absences(availability: list[Availability], assignments) -> int:
    """シフト本体にしか書かれていない不在を availability に反映し、変えたコマ数を返す。

    希望は空欄(出勤可)のまま、シフト本体に「海外逃亡中」「サッカーしにいく」等と
    書かれている人がいる。組み方ではなく条件なので、方式への入力にも必要になる。
    1日を通して仕事・休憩・待機がなく不在だけの人は、空欄のコマも含めて不参加とみなす。
    44th検証データ限定。実運用では希望データに揃っている前提とする。
    """
    absent: dict[tuple[str, str], str | None] = {}
    statuses: dict[str, set[str]] = {}
    for a in assignments:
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


def _backfill_from_shift(name: str, shift_csv: str) -> dict[int, tuple[bool, str | None]]:
    """希望が消失した人の availability を、シフト本体の割当から逆生成する。

    シフト本体で「不可」= unavailable、それ以外 = available とする。
    """
    df = pd.read_csv(shift_csv, skiprows=1, dtype=str)
    df = df[df["名前"].notna()]
    row = df[df["名前"].map(_norm_name) == name]
    if len(row) == 0:
        return {idx: (True, "シフト本体から補完(本体欠落)") for idx in range(N_SLOTS)}
    # 列名は 6:00、SLOT 側は 06:00 なので、ゼロ埋めしてから突き合わせる
    cells = {_pad_time(c): v for c, v in row.iloc[0].items()}
    res: dict[int, tuple[bool, str | None]] = {}
    for time, idx in TIME_TO_INDEX.items():
        val = cells.get(time)
        if pd.notna(val) and str(val).strip() == "不可":
            res[idx] = (False, "シフト本体から補完(不可)")
        else:
            res[idx] = (True, "シフト本体から補完(不可以外)")
    return res
