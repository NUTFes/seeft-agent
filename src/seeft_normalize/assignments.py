"""ASSIGNMENT 正規化: 既存晴れシフト → Assignment[]。

DESIGN.md「ASSIGNMENT(シフトセル)の状態語彙」準拠。
- マスタに存在するタスク名 → assigned
- おやすみ/いない/不可/参加不可 → unavailable
- 院講待機 → standby
- バイト/インターン/他サークル/合唱/国名・サークル名 等の外部予定 → unavailable
- 空セル → unassigned
- 休憩(専用列の数値ではなくセルに「休憩」が入る場合) → break

タスク名照合は TASK.name の完全一致。一致しないものを状態語彙で振り分ける。
同じ名前のタスクが複数の日程にあるため、対象(day × weather)のタスクを優先して引く。
"""

from __future__ import annotations

import re

import pandas as pd

from .schema import AssignStatus, Assignment
from .slots import N_SLOTS, TIME_TO_INDEX

# 完全一致で判定する非タスク状態語彙(部分一致だと「休憩所設営」等を誤爆するため)
_BREAK_EXACT = {"休憩"}
_STANDBY_EXACT = {"院講待機"}
# タスクマスタにも同名があるが、セルではタスクではなく状態として扱う語
STATUS_WORDS = _BREAK_EXACT | _STANDBY_EXACT
# 明示的な不在を表す既知の語(完全一致)。これ以外のマスタ外セルも unavailable に倒すが、
# 評価で「申告された不在」と「単なる外部予定」を区別したい場合に参照できる。
_UNAVAILABLE_EXACT = {"おやすみ", "いない", "不可", "参加不可"}


def _pad_time(c) -> str:
    s = str(c).strip()
    if ":" not in s:
        return s
    h, m = s.split(":")
    return f"{int(h):02d}:{int(m):02d}"


def _norm_name(v) -> str:
    if v is None or pd.isna(v):
        return ""
    return re.sub(r"\s+", " ", str(v).replace("\u3000", " ")).strip()


def _classify(cell: str, task_name_to_id: dict[str, str]):
    """セル値 → (status, task_id)。

    状態語彙はタスクマスタ一致より優先するが、誤爆を防ぐため
    休憩/院講待機は完全一致、不在系は完全一致または既知の不在語のみで判定する。
    (「休憩所設営」等のタスク名を break に誤分類しないため)
    """
    s = cell.strip()
    if not s:
        return AssignStatus.unassigned, None
    if s in _BREAK_EXACT:
        return AssignStatus.break_, None
    if s in _STANDBY_EXACT:
        return AssignStatus.standby, None
    if s in _UNAVAILABLE_EXACT:
        return AssignStatus.unavailable, None
    if s in task_name_to_id:
        return AssignStatus.assigned, task_name_to_id[s]
    # マスタ外かつ状態語彙でもない → 外部予定(バイト/インターン/国名/サークル名等)
    return AssignStatus.unavailable, None


def build_task_name_index(scope_tasks, all_tasks) -> dict[str, str]:
    """タスク名 → task_id の対応表。対象(day × weather)のタスクを優先する。

    対象外のタスクも引けるようにするのは、前日の作業が当日の早朝に食い込む等で、
    シフト本体に対象外のタスク名が現れるため。これを外すと不在(unavailable)に化ける。
    """
    index: dict[str, str] = {}
    for t in scope_tasks:
        if t.name in index:
            raise ValueError(
                f"対象タスクの名前が重複: {t.name} ({index[t.name]}, {t.task_id})")
        index[t.name] = t.task_id
    for t in all_tasks:
        index.setdefault(t.name, t.task_id)
    return index


def normalize_assignments(shift_csv: str, day: str, people,
                          scope_tasks, all_tasks) -> list[Assignment]:
    name2pid = {_norm_name(p.name): p.person_id for p in people}
    task_name_to_id = build_task_name_index(scope_tasks, all_tasks)

    df = pd.read_csv(shift_csv, skiprows=1, dtype=str)
    df = df[df["名前"].notna()].reset_index(drop=True)
    time_cols = [c for c in df.columns if re.match(r"^\d+:\d{2}$", str(c))]

    out: list[Assignment] = []
    for _, row in df.iterrows():
        pid = name2pid.get(_norm_name(row.get("名前")))
        if pid is None:
            continue
        for c in time_cols:
            idx = TIME_TO_INDEX.get(_pad_time(c))
            if idx is None:
                continue
            raw = row[c]
            cell = "" if pd.isna(raw) else str(raw)
            status, task_id = _classify(cell, task_name_to_id)
            out.append(Assignment(
                person_id=pid,
                slot_id=f"{day}_{idx:02d}",
                task_id=task_id,
                status=status,
                raw=(cell.strip() or None),
            ))
    return out
