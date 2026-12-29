"""Hard 制約(H1–H8)のチェック。SCORING.md §3.1 準拠。

違反の数え方
- H1 在席一意性: 人 × コマ
- H2 不在尊重:   人 × コマ
- H3/H4 人数:    タスク × 稼働コマ(開始時刻 <= コマ < 終了時刻)
- H5 レベル適合: L3 は 人 × コマ、L2 は タスク × コマ
- H8 食事:       人 × 食事。食事の時間帯の前後まで働いているのに、食事がない
- H6 キーマン / H7 ワープ: 判定に使うデータが未整備のため評価しない。
  0件と区別できるように not_evaluated で返す
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from itertools import groupby

from pydantic import BaseModel

from seeft_normalize.schema import (
    AssignStatus, Assignment, Constraint, Hardness, IntermediateSchema, belongs)

from .context import EvalContext
from .violation import Violation

NOT_EVALUATED = {
    "keyman": "鍵保持者・責任者のデータがない(SCORING.md §8)",
    "warp": "near_places 辞書が未整備のため soft(S4)で扱う(SCORING.md §3.1)",
}


class HardCheckResult(BaseModel):
    violations: list[Violation]
    counts: dict[str, int]         # type → 違反件数(0件の type も含む)
    not_evaluated: dict[str, str]  # type → 評価しなかった理由
    # H1–H8 では違反にならないが、多ければシフト表を疑うべき割り当て(人 × コマ)
    assigned_outside_window: int   # タスクの稼働時間外
    assigned_out_of_scope: int     # 対象(day × weather)にない task_id

    @property
    def total(self) -> int:
        return len(self.violations)

    @property
    def feasible(self) -> bool:
        return not self.violations


def _violation(c: Constraint, message: str, **kwargs) -> Violation:
    if c.raw_text:
        message += f"(元のルール: {c.raw_text})"
    return Violation(constraint_id=c.constraint_id, type=c.type, message=message, **kwargs)


def _check_uniqueness(c: Constraint, ctx: EvalContext) -> list[Violation]:
    return [
        _violation(c, f"{pid} が {ctx.slots[sid].time} に複数のタスクに入っている: "
                      f"{', '.join(sorted(task_ids))}",
                   cells=[(pid, sid)], slot_id=sid)
        for (pid, sid), task_ids in ctx.tasks_by_cell.items() if len(task_ids) > 1
    ]


def _check_availability(c: Constraint, ctx: EvalContext) -> list[Violation]:
    return [
        _violation(c, f"{pid} は {ctx.slots[sid].time} に不在の申告がある"
                      f"(理由: {ctx.unavailable[pid, sid]})",
                   cells=[(pid, sid)], slot_id=sid)
        for pid, sid in ctx.tasks_by_cell if (pid, sid) in ctx.unavailable
    ]


def _check_staff(c: Constraint, ctx: EvalContext) -> list[Violation]:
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


def _check_level_fit(c: Constraint, ctx: EvalContext) -> list[Violation]:
    task, owner = ctx.tasks[c.params["task_id"]], c.params["owner_bureau"]
    out = []
    for sid in ctx.slots:
        members = sorted(ctx.members.get((task.task_id, sid), ()))
        others = [pid for pid in members if not belongs(ctx.people[pid].bureau, owner)]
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


def _check_meal(c: Constraint, ctx: EvalContext) -> list[Violation]:
    """時間帯に n コマ続けて出られない人と、その前に帰るか、後から来る人は対象外。

    時間帯の外で食べた場合も、食事はあったとみなす。
    """
    task, n = ctx.tasks[c.params["task_id"]], c.params["slots"]
    window = ctx.active_slots(task)
    if len(window) < n:
        return []
    order = list(ctx.slots)
    start, end = order.index(window[0]), order.index(window[-1])
    out = []
    for pid in ctx.workers:
        work = [i for i, s in enumerate(ctx.day(pid)) if s == AssignStatus.assigned]
        if work[0] > end or work[-1] < start:
            continue
        longest = lambda flags: max((len(list(g)) for x, g in groupby(flags) if x), default=0)
        if longest((pid, sid) not in ctx.unavailable for sid in window) < n:
            continue
        if longest(task.task_id in ctx.tasks_by_cell.get((pid, sid), ()) for sid in order) < n:
            out.append(_violation(c, f"{pid} に{task.name}の時間がない", task_id=task.task_id,
                                  cells=[(pid, sid) for sid in window]))
    return out


CHECKERS: dict[str, Callable[[Constraint, EvalContext], list[Violation]]] = {
    "uniqueness": _check_uniqueness,
    "availability": _check_availability,
    "staff_min": _check_staff,
    "staff_max": _check_staff,
    "level_fit": _check_level_fit,
    "meal": _check_meal,
}


def build_hard_constraints(schema: IntermediateSchema) -> list[Constraint]:
    """タスクマスタから H1–H5・H8 の CONSTRAINT を作る。両方式の採点に同じものを使う。"""
    def hard(cid: str, type_: str, **params) -> Constraint:
        return Constraint(constraint_id=cid, type=type_, hardness=Hardness.hard, params=params)

    out = [hard("H1", "uniqueness"), hard("H2", "availability")]
    for t in schema.tasks:
        # 「休憩」「院講待機」はマスタにもあるが、セルは break/standby になるので配置人数は常に0
        if t.name in schema.status_words:
            continue
        if schema.is_meal(t):
            # 人数の欄は「1」などの仮の値なので使わない。0名は「この食事はない」という回答
            if t.max_staff != 0:
                out.append(hard(f"H8:{t.task_id}", "meal", task_id=t.task_id,
                                slots=schema.meal_slots(t)))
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
    ctx = EvalContext(schema, assignments)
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
