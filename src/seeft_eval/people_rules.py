"""誰を業務に入れるかの決まり(CONSTRAINT の type「person」「member」)。

採点・方式B・組み直し・診断が、同じ解釈を使うための索引。member の params は member_rules.py。

person の params
- task_id: 業務。none のときだけ省略でき、省略するとすべての業務
- people:  人の一覧
- bound:   all = 全員を、その時間ずっと入れる / any = どの時間も、少なくとも1人を入れる / none = 入れない
- start, end: 時間帯。省略すると業務の始めから終わりまで
- leave:   all のときだけ。離れてよいコマ数の合計。長い業務で休憩を取れるようにする

不在の時間と食事中は、いなくても違反にしない。指名した人が不在なことは、診断で知らせる。
長い業務(leave がある)の途中で、別の業務にも指名されていれば、その間は長い業務にいなくてよい。
指名された人は、担当局の人でなくても、レベル3の業務に入れる。名前を挙げて頼んでいるため。
同じ理由で、member の「〇〇だけにする」「〇〇は入れない」よりも、指名を優先する。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from seeft_normalize.schema import Constraint

from .context import EvalContext
from .member_rules import ORGANIZATION, MemberParams, matches
from .member_rules import TYPE as MEMBER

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


@dataclass(frozen=True)
class Quota:
    """slots のどのコマも、業務に入る who の人数を low 以上 high 以下にする。"""
    rule: Constraint
    who: frozenset[str]
    task_id: str
    slots: tuple[str, ...]
    low: int
    high: int | None

    def present(self, ctx: EvalContext, sid: str) -> set[str]:
        """入っている人。該当者が low 人しか出勤していなければ、代わりがいないので、食事中の人も含める。"""
        there = self.who & ctx.members.get((self.task_id, sid), set())
        return there | {p for p in self.who if self.tight(ctx, sid) and ctx.tasks_by_cell.get((p, sid), set()) & ctx.meals}

    def tight(self, ctx: EvalContext, sid: str) -> bool:
        return self.low > 0 and sum((p, sid) not in ctx.unavailable for p in self.who) <= self.low

    def off(self, n: int) -> int:
        """範囲から何人ずれているか。"""
        return max(self.low - n, 0 if self.high is None else n - self.high, 0)


@dataclass
class PeopleRules:
    always: list[Always] = field(default_factory=list)
    any_of: list[AnyOf] = field(default_factory=list)
    # (人, コマ) → [(業務か、すべての業務なら None, 決まり)]
    banned: dict[tuple[str, str], list[tuple[str | None, Constraint]]] = field(
        default_factory=lambda: defaultdict(list))
    invited: set[tuple[str, str]] = field(default_factory=set)  # (業務, 指名された人)
    exempt: set[tuple[str, str]] = field(default_factory=set)   # (業務, 担当局でなくてもレベル3の業務に入れる人)
    quotas: list[Quota] = field(default_factory=list)
    # (業務, コマ) → [(入れない人, 決まり)]。member の all と none
    closed: dict[tuple[str, str], list[tuple[frozenset[str], Constraint]]] = field(
        default_factory=lambda: defaultdict(list))

    @classmethod
    def of(cls, ctx: EvalContext, constraints: Iterable[Constraint]) -> PeopleRules:
        out, constraints = cls(), list(constraints)
        decided = {c.params["task_id"] for c in constraints if c.type.startswith("staff_") and "task_id" in c.params}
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
        out.exempt = set(out.invited)
        for c in constraints:
            if c.type == MEMBER:
                out._member(ctx, c, decided)
        return out

    def _member(self, ctx: EvalContext, c: Constraint, decided: set[str]) -> None:
        p, task = MemberParams.model_validate(c.params), ctx.tasks[c.params["task_id"]]
        # やらない業務と、何人必要か分からないので誰も割り当てない業務は、見ない
        if task.max_staff == 0 or (task.task_id in ctx.undecided and task.task_id not in decided):
            return
        fits = lambda who: frozenset(pid for pid, x in ctx.people.items() if who and matches(x, who, task.owner_bureau))
        who, slots = fits(p.who), tuple(s for s in ctx.active_slots(task)
                                        if (p.start or "") <= ctx.slots[s].time < (p.end or "24:00"))
        hard = c.hardness == "hard"
        if p.bound in ("all", "none"):
            out = who if p.bound == "none" else frozenset(ctx.people) - who
            out -= {pid for tid, pid in self.invited if tid == task.task_id}
            if hard:
                for s in slots:
                    self.closed[task.task_id, s].append((out, c))
            else:  # 「できれば」なら、なるべく少なくする
                self.quotas.append(Quota(c, out, task.task_id, slots, 0, 0))
            if hard and p.bound == "all" and not (p.start or p.end):
                self.exempt |= {(task.task_id, pid) for pid in fits([w for w in p.who if w.startswith(ORGANIZATION)])}
        else:
            self.quotas.append(Quota(c, who, task.task_id, slots, 0 if p.bound == "max" else p.n,
                                     None if p.bound == "min" else p.n))
            # 「他局の人を2人まで」「ちょうど2人」は、その人数だけ頼むという意味なので、担当局だけの業務にも入れる。
            # 「2人以上」は上限がないので、例外にしない(担当局だけという決まりが意味を失う)
            invited = {"max": ("bureau:",), "exact": ORGANIZATION}.get(p.bound)
            if hard and invited and not (p.start or p.end):
                self.exempt |= {(task.task_id, pid) for pid in fits([w for w in p.who if w.startswith(invited)])}

    def __bool__(self) -> bool:
        return bool(self.always or self.any_of or self.banned or self.quotas or self.closed)

    def may_join(self, pid: str, sid: str, tid: str) -> bool:
        return (all(t not in (None, tid) for t, _ in self.banned.get((pid, sid), ()))
                and not any(pid in out for out, _ in self.closed.get((tid, sid), ())))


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
