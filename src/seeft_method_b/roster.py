"""配置人数に、個人を割り当てる(暫定版)。

前のコマと同じ仕事を続けられる人を残し、足りない分は稼働の少ない人から入れる。
休憩・移動・交代・連続稼働(S3–S8)はまだ考慮しない。これらの type に対応するときに、
この処理を CP-SAT に置き換える。
"""

from __future__ import annotations

from collections import Counter

from seeft_eval.context import EvalContext
from seeft_normalize.schema import AssignStatus, Assignment, IntermediateSchema

from .compiler import HeadcountPlan


def assign_people(schema: IntermediateSchema, plan: HeadcountPlan) -> list[Assignment]:
    ctx = EvalContext(schema, [])
    load: Counter[str] = Counter()
    previous: dict[str, str] = {}
    out = []
    for sid in ctx.slots:
        need = {(tid, b): n for (tid, s), row in plan.counts.items() if s == sid
                for b, n in row.items()}
        free = {pid for pid in ctx.people if (pid, sid) not in ctx.unavailable}
        now: dict[str, str] = {}
        for pid, tid in previous.items():
            key = (tid, ctx.people[pid].bureau)
            if pid in free and need.get(key, 0) > 0:
                now[pid] = tid
                need[key] -= 1
        for (tid, bureau), n in sorted(need.items()):
            spare = sorted((p for p in free - now.keys() if ctx.people[p].bureau == bureau),
                           key=lambda p: (load[p], p))
            now.update(dict.fromkeys(spare[:n], tid))
        load.update(now.keys())
        previous = now
        for pid in ctx.people:
            status = (AssignStatus.assigned if pid in now else AssignStatus.unassigned
                      if pid in free else AssignStatus.unavailable)
            out.append(Assignment(person_id=pid, slot_id=sid, task_id=now.get(pid),
                                  status=status))
    return out
