"""採点で共有する、シフト表の索引。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from seeft_normalize.schema import AssignStatus, Assignment, IntermediateSchema, Task


MEAL = "meal"  # 食事中。Assignment では assigned だが、仕事には数えない


class EvalContext:
    """チェッカが共有する索引。入力の形式が壊れていれば ValueError にする。

    壊れた割り当てを読み飛ばすと、違反が少なく見えてしまうため。
    """

    def __init__(self, schema: IntermediateSchema, assignments: Iterable[Assignment]):
        self.people = {p.person_id: p for p in schema.people}
        self.tasks = {t.task_id: t for t in schema.tasks}
        self.status_words = schema.status_words
        self.meals = {t.task_id for t in schema.tasks if schema.is_meal(t)}
        self.undecided = {t.task_id for t in schema.tasks if schema.is_undecided(t)}
        self.slots = {s.slot_id: s for s in sorted(schema.slots, key=lambda s: s.index)}
        self.unavailable = {(a.person_id, a.slot_id): a.reason
                            for a in schema.availability if not a.available}
        # 出勤の判定は status=assigned だけで行う(SCORING.md §7-3)
        self.tasks_by_cell: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.members: dict[tuple[str, str], set[str]] = defaultdict(set)
        self._status: dict[tuple[str, str], AssignStatus] = {}
        for a in assignments:
            if a.person_id not in self.people:
                raise ValueError(f"存在しない person_id: {a.person_id}")
            if a.slot_id not in self.slots:
                raise ValueError(f"存在しない slot_id: {a.slot_id}")
            if a.status != AssignStatus.assigned:
                self._status.setdefault((a.person_id, a.slot_id), a.status)
                continue
            if a.task_id is None:
                raise ValueError(f"assigned なのに task_id がない: {a.person_id} {a.slot_id}")
            self.tasks_by_cell[a.person_id, a.slot_id].add(a.task_id)
            self.members[a.task_id, a.slot_id].add(a.person_id)
            self._status[a.person_id, a.slot_id] = a.status
        # 1日の中で仕事に1コマ以上入った人。食事だけの人は含まない
        self.workers = sorted({pid for (pid, _), ids in self.tasks_by_cell.items()
                               if ids - self.meals})

    def job(self, pid: str, sid: str) -> str | None:
        """そのコマの仕事。二重割り当て(H1違反)なら、代表として ID が最小のもの。食事は含まない。"""
        return min(self.tasks_by_cell.get((pid, sid), set()) - self.meals, default=None)

    def day(self, pid: str) -> list[str]:
        """1日分の status をコマ順に返す。セルがなければ unassigned、食事中は MEAL とする。"""
        return [MEAL if (pid, sid) in self.tasks_by_cell and not self.job(pid, sid)
                else self._status.get((pid, sid), AssignStatus.unassigned) for sid in self.slots]

    def active_slots(self, task: Task) -> list[str]:
        """稼働コマ。時刻は HH:MM にゼロ埋め済みなので文字列のまま比較できる。"""
        if task.start_time is None or task.end_time is None:
            return []
        return [s.slot_id for s in self.slots.values()
                if task.start_time <= s.time < task.end_time]

    def where(self, task: Task, slot_id: str) -> str:
        return f"{task.name}({task.task_id}) {self.slots[slot_id].time}"
