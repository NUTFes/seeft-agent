"""ASSIGNMENT 正規化: 既存晴れシフト → Assignment[]。

DESIGN.md「ASSIGNMENT(シフトセル)の状態語彙」準拠。
- マスタに存在するタスク名 → assigned
- おやすみ/いない/不可/参加不可、当日の欠席(absent_on_day) → unavailable
- 院講待機 → standby
- バイト/インターン/他サークル/合唱/国名・サークル名 等の外部予定 → unavailable
- 空セル → unassigned
- 休憩(専用列の数値ではなくセルに「休憩」が入る場合) → break

タスク名照合は TASK.name の完全一致。一致しないものを状態語彙で振り分ける。
同じ名前のタスクが複数の日程にあるため、対象(day × weather)のタスクを優先して引く。
対象の中にも同じ名前があれば、その時刻にやっているものにする。
"""

from __future__ import annotations

import difflib
from pathlib import Path

from .schema import AssignStatus, Assignment, Task
from .source import Issues, SourceFormat, Words, clean, match_names, read_table, time_columns


def _classify(cell: str, words: Words) -> AssignStatus | None:
    """状態の語なら status。タスク名か、知らない語なら None。

    状態語彙はタスクマスタ一致より優先するが、「休憩所設営」等のタスク名を
    break に誤分類しないため、完全一致でだけ判定する。
    """
    s = cell.strip()
    if not s:
        return AssignStatus.unassigned
    if s in words.break_:
        return AssignStatus.break_
    if s in words.standby:
        return AssignStatus.standby
    if s in words.absent or s in words.absent_on_day:
        return AssignStatus.unavailable
    return None


def build_task_name_index(scope_tasks: list[Task], all_tasks: list[Task]) -> dict[str, list[Task]]:
    """タスク名 → タスク。対象(day × weather)のタスクを優先する。

    対象外のタスクも引けるようにするのは、前日の作業が当日の早朝に食い込む等で、
    シフト本体に対象外のタスク名が現れるため。これを外すと不在(unavailable)に化ける。
    対象に同じ名前が2つ以上あれば、全部を返す。どれかは時刻で決める(pick_task)。
    """
    index: dict[str, list[Task]] = {}
    for t in scope_tasks:
        index.setdefault(t.name, []).append(t)
    for t in all_tasks:
        index.setdefault(t.name, [t])
    return index


def pick_task(same: list[Task], time: str) -> tuple[Task, bool]:
    """(同じ名前のタスクのうち、その時刻のもの, 1つに決められたか)

    決められなければ、人数が書いてあるもの、時間の短いものを優先する。
    """
    active = [t for t in same if t.start_time and t.end_time and t.start_time <= time < t.end_time]
    minutes = lambda v: int(v[:2]) * 60 + int(v[3:])
    best = min(active or same, key=lambda t: (
        t.min_staff is None, minutes(t.end_time) - minutes(t.start_time) if t.start_time and t.end_time else 0,
        t.task_id))
    return best, len(active) == 1 or len(same) == 1


def normalize_assignments(shift_csv: Path, day: str, people, scope_tasks, all_tasks,
                          fmt: SourceFormat, issues: Issues) -> list[Assignment]:
    by_name = build_task_name_index(scope_tasks, all_tasks)
    df = read_table(shift_csv, "grid", fmt, issues)
    if df is None:
        return []
    cols = time_columns(df)
    # 括弧の全角・半角など、表記の揺れだけが違うセルを引くため。名前が衝突するときは引かない
    task_keys: dict[str, str | None] = {}
    for n in by_name:
        task_keys[clean(n)] = None if clean(n) in task_keys else n

    out: list[Assignment] = []
    for pid, row in zip(match_names(df, people, shift_csv, issues), df.to_dict("records")):
        if pid is None:
            continue
        for c, idx in cols.items():
            cell = str(row[c] or "").strip()
            status, task_id = _classify(cell, fmt.words), None
            name = cell if cell in by_name else task_keys.get(clean(cell))
            if status is None and name:
                status = AssignStatus.assigned
                task, sure = pick_task(by_name[name], c)
                task_id = task.task_id
                if name != cell:
                    issues.note("シフトのセルとタスク名で、全角・半角か空白だけが違う。同じタスクとみなす",
                                f"{cell} → {name}")
                if not sure:
                    issues.note("同じ名前の業務が2つ以上あり、シフトのセルがどれか時刻で決められない。"
                                "人数が書いてあるもの、時間の短いものとみなす", name)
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
