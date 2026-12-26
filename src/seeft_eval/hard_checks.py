"""Hard 制約(H1–H7)のチェック。SCORING.md §3.1 準拠。

違反の数え方
- H1 在席一意性: 人 × コマ
- H2 不在尊重:   人 × コマ
- H3/H4 人数:    タスク × 稼働コマ(開始時刻 <= コマ < 終了時刻)
- H5 レベル適合: L3 は 人 × コマ、L2 は タスク × コマ
- H6 キーマン / H7 ワープ: 判定に使うデータが未整備のため評価しない。
  0件と区別できるように not_evaluated で返す
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable

from pydantic import BaseModel

from seeft_normalize.assignments import STATUS_WORDS
from seeft_normalize.schema import (
    AssignStatus, Assignment, Constraint, Hardness, IntermediateSchema, Task)

from .violation import Violation

NOT_EVALUATED = {
    "keyman": "鍵保持者・責任者のデータがない(SCORING.md §8)",
    "warp": "near_places 辞書が未整備のため soft(S4)で扱う(SCORING.md §3.1)",
}


class HardCheckResult(BaseModel):
    violations: list[Violation]
    counts: dict[str, int]         # type → 違反件数(0件の type も含む)
    not_evaluated: dict[str, str]  # type → 評価しなかった理由
    # H1–H7 では違反にならないが、多ければシフト表を疑うべき割り当て(人 × コマ)
    assigned_outside_window: int   # タスクの稼働時間外
    assigned_out_of_scope: int     # 対象(day × weather)にない task_id

    @property
    def total(self) -> int:
        return len(self.violations)

    @property
    def feasible(self) -> bool:
        return not self.violations


class _Context:
    """チェッカが共有する索引。入力の形式が壊れていれば ValueError にする。

    壊れた割り当てを読み飛ばすと、違反が少なく見えてしまうため。
    """

    def __init__(self, schema: IntermediateSchema, assignments: Iterable[Assignment]):
        self.people = {p.person_id: p for p in schema.people}
        self.tasks = {t.task_id: t for t in schema.tasks}
        self.slots = {s.slot_id: s for s in schema.slots}
        self.unavailable = {(a.person_id, a.slot_id): a.reason
                            for a in schema.availability if not a.available}
        # 出勤の判定は status=assigned だけで行う(SCORING.md §7-3)
        self.tasks_by_cell: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.members: dict[tuple[str, str], set[str]] = defaultdict(set)
        for a in assignments:
            if a.person_id not in self.people:
                raise ValueError(f"存在しない person_id: {a.person_id}")
            if a.slot_id not in self.slots:
                raise ValueError(f"存在しない slot_id: {a.slot_id}")
            if a.status != AssignStatus.assigned:
                continue
            if a.task_id is None:
                raise ValueError(f"assigned なのに task_id がない: {a.person_id} {a.slot_id}")
            self.tasks_by_cell[a.person_id, a.slot_id].add(a.task_id)
            self.members[a.task_id, a.slot_id].add(a.person_id)

    def active_slots(self, task: Task) -> list[str]:
        """稼働コマ。時刻は HH:MM にゼロ埋め済みなので文字列のまま比較できる。"""
        if task.start_time is None or task.end_time is None:
            return []
        return [s.slot_id for s in self.slots.values()
                if task.start_time <= s.time < task.end_time]

    def where(self, task: Task, slot_id: str) -> str:
        return f"{task.name}({task.task_id}) {self.slots[slot_id].time}"


def _violation(c: Constraint, message: str, **kwargs) -> Violation:
    if c.raw_text:
        message += f"(元のルール: {c.raw_text})"
    return Violation(constraint_id=c.constraint_id, type=c.type, message=message, **kwargs)


def _check_uniqueness(c: Constraint, ctx: _Context) -> list[Violation]:
    return [
        _violation(c, f"{pid} が {ctx.slots[sid].time} に複数のタスクに入っている: "
                      f"{', '.join(sorted(task_ids))}",
                   cells=[(pid, sid)], slot_id=sid)
        for (pid, sid), task_ids in ctx.tasks_by_cell.items() if len(task_ids) > 1
    ]


def _check_availability(c: Constraint, ctx: _Context) -> list[Violation]:
    return [
        _violation(c, f"{pid} は {ctx.slots[sid].time} に不在の申告がある"
                      f"(理由: {ctx.unavailable[pid, sid]})",
                   cells=[(pid, sid)], slot_id=sid)
        for pid, sid in ctx.tasks_by_cell if (pid, sid) in ctx.unavailable
    ]


def _check_staff(c: Constraint, ctx: _Context) -> list[Violation]:
    task, n = ctx.tasks[c.params["task_id"]], c.params["n"]
    is_min = c.type == "staff_min"
    out = []
    for sid in ctx.active_slots(task):
        members = sorted(ctx.members.get((task.task_id, sid), ()))
        if len(members) < n if is_min else len(members) > n:
            limit = f"最低{n}名に対して不足" if is_min else f"最大{n}名を超過"
            out.append(_violation(
                c, f"{ctx.where(task, sid)} は{len(members)}名で、{limit}",
                cells=[(pid, sid) for pid in members], task_id=task.task_id, slot_id=sid))
    return out


def _check_level_fit(c: Constraint, ctx: _Context) -> list[Violation]:
    task, owner = ctx.tasks[c.params["task_id"]], c.params["owner_bureau"]
    out = []
    for sid in ctx.slots:
        members = sorted(ctx.members.get((task.task_id, sid), ()))
        others = [pid for pid in members if ctx.people[pid].bureau != owner]
        if c.params["level"] == 3:
            out += [_violation(
                c, f"{ctx.where(task, sid)} は{owner}だけが担当できるが、"
                   f"{ctx.people[pid].bureau}の {pid} が入っている",
                cells=[(pid, sid)], task_id=task.task_id, slot_id=sid) for pid in others]
        elif members and len(others) == len(members):
            out.append(_violation(
                c, f"{ctx.where(task, sid)} に{owner}の人が1人もいない",
                cells=[(pid, sid) for pid in members], task_id=task.task_id, slot_id=sid))
    return out


CHECKERS: dict[str, Callable[[Constraint, _Context], list[Violation]]] = {
    "uniqueness": _check_uniqueness,
    "availability": _check_availability,
    "staff_min": _check_staff,
    "staff_max": _check_staff,
    "level_fit": _check_level_fit,
}


def build_hard_constraints(schema: IntermediateSchema) -> list[Constraint]:
    """タスクマスタから H1–H5 の CONSTRAINT を作る。両方式の採点に同じものを使う。"""
    def hard(cid: str, type_: str, **params) -> Constraint:
        return Constraint(constraint_id=cid, type=type_, hardness=Hardness.hard, params=params)

    out = [hard("H1", "uniqueness"), hard("H2", "availability")]
    for t in schema.tasks:
        # 「休憩」「院講待機」はマスタにもあるが、セルは break/standby になるので配置人数は常に0
        if t.name in STATUS_WORDS:
            continue
        if t.min_staff is not None:
            out.append(hard(f"H3:{t.task_id}", "staff_min", task_id=t.task_id, n=t.min_staff))
        if t.max_staff is not None:
            out.append(hard(f"H4:{t.task_id}", "staff_max", task_id=t.task_id, n=t.max_staff))
        if t.level in (2, 3) and t.owner_bureau and not t.is_cross_bureau:
            out.append(hard(f"H5:{t.task_id}", "level_fit", task_id=t.task_id,
                            level=t.level, owner_bureau=t.owner_bureau))
    return out


def run_hard_checks(schema: IntermediateSchema, assignments: Iterable[Assignment],
                    constraints: Iterable[Constraint] | None = None) -> HardCheckResult:
    """assignments を採点する。schema.assignments(参照シフト)は使わない。"""
    if constraints is None:
        constraints = build_hard_constraints(schema)
    ctx = _Context(schema, assignments)
    violations: list[Violation] = []
    for c in constraints:
        if c.hardness != Hardness.hard or c.type in NOT_EVALUATED:
            continue
        if c.type not in CHECKERS:
            raise ValueError(f"hard のチェッカがない type: {c.type}({c.constraint_id})")
        violations += CHECKERS[c.type](c, ctx)

    outside = out_of_scope = 0
    for tid in {tid for tid, _ in ctx.members}:
        task = ctx.tasks.get(tid)
        placed = {sid: len(m) for (t, sid), m in ctx.members.items() if t == tid}
        if task is None:
            out_of_scope += sum(placed.values())
        elif task.start_time and task.end_time:
            active = set(ctx.active_slots(task))
            outside += sum(n for sid, n in placed.items() if sid not in active)

    found = Counter(v.type for v in violations)
    return HardCheckResult(
        violations=violations,
        counts={type_: found[type_] for type_ in CHECKERS},
        not_evaluated=NOT_EVALUATED,
        assigned_outside_window=outside,
        assigned_out_of_scope=out_of_scope,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="参照シフトを自己採点し、hard 違反の件数を出す")
    ap.add_argument("schema", help="正規化レイヤーが出力した中間スキーマ JSON")
    args = ap.parse_args()
    with open(args.schema, encoding="utf-8") as f:
        schema = IntermediateSchema.model_validate(json.load(f))
    r = run_hard_checks(schema, schema.assignments)
    print(f"hard違反: {r.total}件")
    for type_, n in r.counts.items():
        print(f"  {type_}: {n}")
    for type_, reason in r.not_evaluated.items():
        print(f"  {type_}: 未評価 - {reason}")
    print(f"参考: 稼働時間外の割り当て {r.assigned_outside_window} / "
          f"対象外タスクの割り当て {r.assigned_out_of_scope}")


if __name__ == "__main__":
    main()
