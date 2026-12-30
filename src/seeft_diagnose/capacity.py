"""最低人数の合計が、出勤できる人数を超えるコマを計算で見つける。

ソルバーは使わない。コマごとに次の2つが成り立てば、最低人数を必ず全部満たせる
(逆に、どちらかが崩れると必ず誰かが足りない)。
- 局: その局にしかできない人数の合計 <= その局の出勤可能人数
      (L3 は最低人数の全員、L2 は同席する1人)
- 全体: 全業務の最低人数の合計 <= 全局の出勤可能人数
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from seeft_eval.context import EvalContext
from seeft_eval.people_rules import PeopleRules
from seeft_normalize.schema import IntermediateSchema, Task, belongs, split_bureaus

ALL = "全体"


def only_owner(t: Task) -> int:
    """最低人数のうち、担当局の人でなければならない人数。"""
    if not t.min_staff or not t.owner_bureau or t.is_cross_bureau:
        return 0
    return {3: t.min_staff, 2: 1}.get(t.level, 0)


@dataclass
class Capacity:
    slots: list[str]
    active: dict[str, set[int]]        # task_id → 稼働コマの番号
    tasks: dict[str, Task]
    have: dict[str, list[int]]         # 局(または全体) → コマごとの出勤可能人数
    guests: Counter[str] = field(default_factory=Counter)  # task_id → 指名された、担当局でない人の数

    @classmethod
    def of(cls, schema: IntermediateSchema) -> Capacity:
        ctx = EvalContext(schema, [])
        slots = list(ctx.slots)
        index = {sid: i for i, sid in enumerate(slots)}
        tasks = {t.task_id: t for t in schema.tasks if t.name not in schema.status_words
                 and not schema.is_meal(t)}
        here = [(p, i) for p in schema.people for sid, i in index.items()
                if (p.person_id, sid) not in ctx.unavailable]
        # 兼任の人は、どの局にも数える。局ごとの不足を、実際より多く言わないため
        present = Counter((b, i) for p, i in here for b in split_bureaus(p.bureau))
        everyone = Counter(i for _, i in here)
        bureaus = sorted(schema.bureaus
                         | {t.owner_bureau for t in tasks.values() if only_owner(t)})
        have = {b: [present[b, i] for i in range(len(slots))] for b in bureaus}
        have[ALL] = [everyone[i] for i in range(len(slots))]
        return cls(slots, {tid: {index[s] for s in ctx.active_slots(t)}
                           for tid, t in tasks.items()}, tasks, have,
                   Counter(tid for tid, pid in PeopleRules.of(ctx, schema.constraints).invited
                           if not belongs(ctx.people[pid].bureau, tasks[tid].owner_bureau)))

    def demand(self, group: str, t: Task) -> int:
        """group の人数のうち、業務 t が必ず使う人数。"""
        if group == ALL:
            return t.min_staff or 0
        if t.owner_bureau != group:
            return 0
        # 指名された他局の人は、担当局だけの業務にも入れる
        return max(0, only_owner(t) - (self.guests[t.task_id] if t.level == 3 else 0))

    def need(self, group: str) -> list[int]:
        return [sum(self.demand(group, t) for tid, t in self.tasks.items() if i in self.active[tid])
                for i in range(len(self.slots))]

    def lack(self, group: str) -> list[int]:
        """コマごとの不足人数(足りていれば0)。"""
        return [max(0, n - h) for n, h in zip(self.need(group), self.have[group])]


def ranges(flags: list[bool]) -> list[range]:
    """True が続く区間。"""
    out, start = [], None
    for i, f in enumerate([*flags, False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append(range(start, i))
            start = None
    return out
