"""人の決まり(type「person」)を、方式Bの2つの段階で使える形にする。

人数を決める段階は、同じ局の人を区別しない。決まりのある人だけは、決まりのあるコマに限って
別の「局」として扱い、1人ずつ区別する。局の名前に印を足した「企画局, #P001」のような札を使うので、
担当局の人かどうか(belongs)は、札のままでも判定できる。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from seeft_eval.context import EvalContext
from seeft_eval.people_rules import AnyOf, PeopleRules
from seeft_normalize.schema import Constraint, belongs

Cell = tuple[str, str]  # (person_id, slot_id)


@dataclass
class Placement:
    """誰をどのコマで区別し、何を求めるか。"""
    rules: PeopleRules
    labels: dict[Cell, str] = field(default_factory=dict)       # 区別する人の札。なければ局のまま
    allowed: dict[tuple[str, str], set[str]] = field(default_factory=dict)  # (札, コマ) → 入れる業務
    fixed: dict[Cell, tuple[str, bool]] = field(default_factory=dict)  # → (業務, 「できれば」か)
    any_of: dict[str, list[AnyOf]] = field(default_factory=lambda: defaultdict(list))  # コマ → 決まり

    def label(self, ctx: EvalContext, pid: str, sid: str) -> str:
        return self.labels.get((pid, sid)) or ctx.people[pid].bureau


def place(ctx: EvalContext, constraints: Iterable[Constraint], active: dict[str, set[str]]) -> Placement:
    """active は 業務 → 稼働コマ。

    離れてよい時間がある人も、ここでは決まりの時間ずっと入れる。いつ離れるかは、休憩を入れる段階で決める。
    """
    constraints = list(constraints)
    out = Placement(PeopleRules.of(ctx, constraints))
    rules = out.rules
    if not rules:
        return out
    levels = {c.params["task_id"]: c.params for c in constraints if c.type == "level_fit"}
    # 重なったら、違反になるもの、離れてよい時間のないもの、短いものの順に優先する
    for a in sorted(rules.always, key=lambda a: (a.rule.hardness != "hard", a.leave > 0, len(a.slots))):
        for s in a.slots:
            if (a.pid, s) not in out.fixed and rules.may_join(a.pid, s, a.task_id):
                out.fixed[a.pid, s] = a.task_id, a.rule.hardness != "hard"
    named = set(out.fixed)
    for r in rules.any_of:
        for s in r.slots:
            out.any_of[s].append(r)
            named |= {(p, s) for p in r.people if (p, s) not in ctx.unavailable}

    def fits(pid: str, sid: str, tid: str) -> bool:
        level = levels.get(tid)
        return rules.may_join(pid, sid, tid) and (
            not level or level["level"] != 3 or belongs(ctx.people[pid].bureau, level["owner_bureau"])
            or (tid, pid) in rules.invited)

    for pid, sid in sorted(named | {c for c in rules.banned if c not in ctx.unavailable}):
        # 入れない業務が同じ人どうしは、区別しなくてよい
        tag = f"#{pid}" if (pid, sid) in named else "#-" + "-".join(
            sorted(t or "*" for t, _ in rules.banned[pid, sid]))
        label = out.labels[pid, sid] = f"{ctx.people[pid].bureau}, {tag}"
        out.allowed[label, sid] = {t for t, slots in active.items() if sid in slots and fits(pid, sid, t)}
    return out
