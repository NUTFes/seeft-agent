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

import difflib
from pathlib import Path

from .schema import AssignStatus, Assignment
from .source import Issues, SourceFormat, Words, clean, match_names, read_table, time_columns


def _classify(cell: str, task_name_to_id: dict[str, str], words: Words):
    """セル値 → (status, task_id)。マスタにも状態語彙にもないセルは status が None。

    状態語彙はタスクマスタ一致より優先するが、「休憩所設営」等のタスク名を
    break に誤分類しないため、完全一致でだけ判定する。
    """
    s = cell.strip()
    if not s:
        return AssignStatus.unassigned, None
    if s in words.break_:
        return AssignStatus.break_, None
    if s in words.standby:
        return AssignStatus.standby, None
    if s in words.absent:
        return AssignStatus.unavailable, None
    if s in task_name_to_id:
        return AssignStatus.assigned, task_name_to_id[s]
    return None, None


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


def normalize_assignments(shift_csv: Path, day: str, people, scope_tasks, all_tasks,
                          fmt: SourceFormat, issues: Issues) -> list[Assignment]:
    try:
        task_name_to_id = build_task_name_index(scope_tasks, all_tasks)
    except ValueError as e:
        issues.error(str(e))
        return []
    df = read_table(shift_csv, "grid", fmt, issues)
    if df is None:
        return []
    cols = time_columns(df)
    # 括弧の全角・半角など、表記の揺れだけが違うセルを引くため。名前が衝突するときは引かない
    task_keys: dict[str, str | None] = {}
    for n in task_name_to_id:
        task_keys[clean(n)] = None if clean(n) in task_keys else n

    out: list[Assignment] = []
    for pid, row in zip(match_names(df, people, shift_csv, issues), df.to_dict("records")):
        if pid is None:
            continue
        for c, idx in cols.items():
            cell = str(row[c] or "").strip()
            status, task_id = _classify(cell, task_name_to_id, fmt.words)
            if status is None and (same := task_keys.get(clean(cell))):
                status, task_id = AssignStatus.assigned, task_name_to_id[same]
                issues.note("シフトのセルとタスク名で、全角・半角か空白だけが違う。同じタスクとみなす",
                            f"{cell} → {same}")
            if status is None:
                # 外部予定(バイト・サークル名など)とみなす。タスク名の書き間違いもここに来る
                status = AssignStatus.unavailable
                if all_tasks:
                    near = difflib.get_close_matches(clean(cell), task_keys, n=1, cutoff=0.8)
                    issues.note(
                        "シフトのセルがタスク名に似ているが一致しない。書き間違いなら直す"
                        "(今は不在として扱う)" if near else
                        "シフトのセルがタスクでも状態の語でもない。外部の予定とみなし、不在として扱う",
                        f"{cell} → {task_keys[near[0]] or near[0]}?" if near else cell)
            out.append(Assignment(
                person_id=pid,
                slot_id=f"{day}_{idx:02d}",
                task_id=task_id,
                status=status,
                raw=(cell or None),
            ))
    return out
