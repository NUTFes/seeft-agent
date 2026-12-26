"""人数の決まっていない業務に、過去の実際のシフトでの人数を付ける。

実績が正しい人数とは限らないので、最低人数にはしない。人数が空欄の業務に限り、
適性人数の仮の目安にする(Task.staff_from_past)。「気合い」のように、書いてあるのに
何人か分からない業務は、実績も参考として見せるだけで、人数は決めない。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from statistics import median

from .schema import AssignStatus, IntermediateSchema, PastStaff, Slot, Task
from .slots import N_SLOTS, build_slots
from .source import clean


def _typical(counts: list[int]) -> int:
    return int(median(counts) + 0.5) if counts else 0


def _end(slot: Slot) -> str:
    slots = build_slots(slot.day)
    return slots[slot.index + 1].time if slot.index + 1 < N_SLOTS else "24:00"


def _past_staff(task: Task, count: Counter[str], slots: list[Slot], source: str) -> PastStaff:
    """task は過去の側の業務。時間帯は、その年の登録のものを使う。"""
    window = [s for s in slots if task.start_time and task.end_time
              and task.start_time <= s.time < task.end_time]
    typical = _typical([count[s.slot_id] for s in window])
    seen = [s for s in (window if typical else slots) if count[s.slot_id]]
    return PastStaff(source=source, typical=typical,
                     seen=_typical([count[s.slot_id] for s in seen]),
                     start=seen[0].time if seen else None, end=_end(seen[-1]) if seen else None,
                     outside=bool(window and seen and not typical))


def add_past_staff(schema: IntermediateSchema, past: IntermediateSchema) -> list[str]:
    """schema.tasks を直接変える。過去のシフトに同じ名前がなかった業務名を返す。

    past は、同じ日の過去のシフトが入った中間スキーマ。schema 自身でもよい。
    """
    slots = sorted(past.slots, key=lambda s: s.index)
    members: dict[str, Counter[str]] = defaultdict(Counter)
    for a in past.assignments:
        if a.status == AssignStatus.assigned and a.task_id:
            members[a.task_id][a.slot_id] += 1
    same: dict[str, list[Task]] = defaultdict(list)
    for t in past.tasks:
        same[clean(t.name)].append(t)
    lost = []
    for t in undecided_tasks(schema):
        found = same[clean(t.name)]
        if len(found) != 1:  # 同じ名前が2つ以上あれば、どちらの実績か決められない
            lost.append(t.name)
            continue
        t.past_staff = _past_staff(found[0], members[found[0].task_id], slots,
                                   past.meta.get("source", "過去"))
        if t.past_staff.typical and not t.staff_word:
            t.opt_staff, t.staff_from_past = t.past_staff.typical, True
    return lost


def undecided_tasks(schema: IntermediateSchema) -> Iterable[Task]:
    return [t for t in schema.tasks if schema.is_undecided(t)]
