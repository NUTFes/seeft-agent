"""特定の人を業務に入れる・入れない決まり(CONSTRAINT の type「person」)。

採点・方式B・組み直し・診断が、同じ解釈を使うための索引。

params
- task_id: 業務。none のときだけ省略でき、省略するとすべての業務
- people:  人の一覧
- bound:   all = 全員を、その時間ずっと入れる / any = どの時間も、少なくとも1人を入れる / none = 入れない
- start, end: 時間帯。省略すると業務の始めから終わりまで
- leave:   all のときだけ。離れてよいコマ数の合計。長い業務で休憩を取れるようにする

不在の時間と食事中は、いなくても違反にしない。指名した人が不在なことは、診断で知らせる。
長い業務(leave がある)の途中で、別の業務にも指名されていれば、その間は長い業務にいなくてよい。
指名された人は、担当局の人でなくても、レベル3の業務に入れる。名前を挙げて頼んでいるため。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from seeft_normalize.schema import Constraint

from .context import EvalContext

TYPE = "person"


class PersonParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    people: list[str] = Field(min_length=1)
    bound: Literal["all", "any", "none"]
    start: str | None = None
    end: str | None = None
    leave: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _consistent(self):
        if self.task_id is None and self.bound != "none":
            raise ValueError("task_id を省略できるのは、bound が none のときだけ")
        if self.leave and self.bound != "all":
            raise ValueError("leave を書けるのは、bound が all のときだけ")
        if self.start and self.end and self.start >= self.end:
            raise ValueError("start は end より前にする")
        return self


@dataclass(frozen=True)
class Always:
    """1人を、slots の間ずっと業務に入れる。"""
    rule: Constraint
    pid: str
    task_id: str
    slots: tuple[str, ...]  # いなければならないコマ。不在のコマは含まない
    leave: int
    absent: tuple[str, ...]  # 決まりの時間のうち、不在のコマ


@dataclass(frozen=True)
class AnyOf:
    """slots の間、people の少なくとも1人を業務に入れる。"""
    rule: Constraint
    people: tuple[str, ...]
    task_id: str
    slots: tuple[str, ...]  # 1人でも出勤できるコマだけ
    absent: tuple[str, ...]  # 全員が不在のコマ


@dataclass
class PeopleRules:
    always: list[Always] = field(default_factory=list)
    any_of: list[AnyOf] = field(default_factory=list)
    # (人, コマ) → [(業務か、すべての業務なら None, 決まり)]
    banned: dict[tuple[str, str], list[tuple[str | None, Constraint]]] = field(
        default_factory=lambda: defaultdict(list))
    invited: set[tuple[str, str]] = field(default_factory=set)  # (業務, 指名された人)

    @classmethod
    def of(cls, ctx: EvalContext, constraints: Iterable[Constraint]) -> PeopleRules:
        out = cls()
        for c in constraints:
            if c.type != TYPE:
                continue
            p = PersonParams.model_validate(c.params)
            if p.task_id and ctx.tasks[p.task_id].max_staff == 0:  # 「この業務はやらない」という回答
                continue
            slots = list(ctx.slots) if p.task_id is None else ctx.active_slots(ctx.tasks[p.task_id])
            slots = [s for s in slots if (p.start or "") <= ctx.slots[s].time < (p.end or "24:00")]
            here = lambda pid: [s for s in slots if (pid, s) not in ctx.unavailable]
            if p.bound == "none":
                for pid in p.people:
                    for s in slots:
                        out.banned[pid, s].append((p.task_id, c))
            elif p.bound == "all":
                for pid in dict.fromkeys(p.people):
                    at = here(pid)
                    out.always.append(Always(c, pid, p.task_id, tuple(at), p.leave,
                                             tuple(s for s in slots if s not in set(at))))
            else:
                at = {s for pid in p.people for s in here(pid)}
                out.any_of.append(AnyOf(c, tuple(dict.fromkeys(p.people)), p.task_id,
                                        tuple(s for s in slots if s in at),
                                        tuple(s for s in slots if s not in at)))
        tight = {(a.pid, s) for a in out.always if not a.leave and a.rule.hardness == "hard" for s in a.slots}
        out.always = [replace(a, slots=tuple(s for s in a.slots if (a.pid, s) not in tight)) if a.leave else a
                      for a in out.always]
        out.invited = {(a.task_id, a.pid) for a in out.always} | {
            (r.task_id, p) for r in out.any_of for p in r.people}
        return out

    def __bool__(self) -> bool:
        return bool(self.always or self.any_of or self.banned)

    def may_join(self, pid: str, sid: str, tid: str) -> bool:
        return all(t not in (None, tid) for t, _ in self.banned.get((pid, sid), ()))


def missing_slots(rule: Always, ctx: EvalContext) -> list[str]:
    """業務にも食事にもいないコマ。leave を引く前の全部。"""
    return [s for s in rule.slots
            if not ctx.tasks_by_cell.get((rule.pid, s), set()) & (ctx.meals | {rule.task_id})]


def empty_slots(rule: AnyOf, ctx: EvalContext) -> list[str]:
    """誰もいないコマ。出勤している人が1人だけなら、その人の食事中は数えない。"""
    out = []
    for s in rule.slots:
        here = [p for p in rule.people if (p, s) not in ctx.unavailable]
        jobs = [ctx.tasks_by_cell.get((p, s), set()) for p in here]
        if not any(rule.task_id in j for j in jobs) and not (len(here) == 1 and jobs[0] & ctx.meals):
            out.append(s)
    return out
