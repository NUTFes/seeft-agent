"""方式B でシフトを作る。

    uv run python -m seeft_method_b.run 中間スキーマJSON --out シフトJSON [--declarations 宣言JSON]

--declarations を省略すると、タスクマスタの人数とレベルから宣言を作る(LLM は使わない)。
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from seeft_eval.config import load_config
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import PEOPLE_TYPES, build_hard_constraints, run_hard_checks
from seeft_eval.soft_scores import build_soft_constraints
from seeft_normalize.schema import Assignment, Constraint, Hardness, IntermediateSchema

from .compiler import HeadcountPlan, plan_headcount
from .declarations import parse_declarations
from .roster import STEPS, assign_people, summarize_rest


def default_declarations(schema: IntermediateSchema) -> list[Constraint]:
    """評価と同じ hard 制約と soft 制約。適性人数だけは、タスクごとに宣言する。"""
    return build_hard_constraints(schema) + [
        Constraint(constraint_id=f"S2:{t.task_id}", type="staff_opt", hardness=Hardness.soft,
                   params={"task_id": t.task_id, "n": t.opt_staff})
        for t in schema.tasks if t.opt_staff] + [
        c for c in build_soft_constraints(load_config()) if c.type != "staff_opt"]


def generate_shift(schema: IntermediateSchema,
                   declarations: Iterable[dict | Constraint] | None = None,
                   time_limit: float = 5, steps: int = STEPS) -> tuple[list[Assignment], HeadcountPlan]:
    schema = schema.without_reference()  # 参照シフトが見えない状態で解く
    if declarations is None:
        declarations = default_declarations(schema)
    constraints = parse_declarations(declarations, schema)
    plan = plan_headcount(schema, constraints, time_limit)
    return assign_people(schema, plan, constraints, steps), plan


def shortages_by_meals(schema: IntermediateSchema, constraints: list[Constraint],
                       plan: HeadcountPlan, time_limit: float = 5) -> tuple[int, list[str]]:
    """食事を優先したために増えた不足。(件数, 「時刻 業務名」の一覧) を返す。"""
    if not plan.meals:
        return 0, []
    schema = schema.without_reference()
    base = plan_headcount(schema, [c for c in constraints if c.type != "meal"], time_limit)
    need = {c.params["task_id"]: c.params["n"] for c in constraints if c.type == "staff_min"}
    names = {t.task_id: t.name for t in schema.tasks}

    def short(p: HeadcountPlan, sid: str) -> set[str]:
        return {tid for (tid, s), row in p.counts.items()
                if s == sid and sum(row.values()) < need.get(tid, 0)}

    where = defaultdict(list)
    for s in schema.slots:
        if plan.short.get(s.slot_id, 0) > base.short.get(s.slot_id, 0):
            for tid in sorted(short(plan, s.slot_id) - short(base, s.slot_id)):
                where[names[tid]].append(s.time)
    return plan.shortages - base.shortages, [
        f"{name}({'・'.join(times)})" for name, times in where.items()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="正規化レイヤーが出力した中間スキーマ JSON")
    ap.add_argument("--out", required=True, help="シフトの出力先 JSON")
    ap.add_argument("--declarations", help="CONSTRAINT の配列の JSON")
    ap.add_argument("--time-limit", type=float, default=5, help="1コマ・1段階あたりの秒数")
    ap.add_argument("--steps", type=int, default=STEPS,
                    help="休憩・移動などのために組み替えを試す回数。多いほど良くなり、時間がかかる")
    args = ap.parse_args()

    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    declarations = (json.loads(Path(args.declarations).read_text(encoding="utf-8"))
                    if args.declarations else None)
    constraints = parse_declarations(
        default_declarations(schema) if declarations is None else declarations, schema)
    shift, plan = generate_shift(schema, constraints, args.time_limit, args.steps)
    Path(args.out).write_text(json.dumps(
        {"assignments": [a.model_dump(mode="json") for a in shift]}, ensure_ascii=False),
        encoding="utf-8")
    keep = ("誰を入れるかの決まりを守るなら、" if any(c.type in PEOPLE_TYPES for c in constraints) else "")
    proof = (f"{keep}これ以上は減らせない" if plan.shortages == plan.shortage_bound
             else f"{plan.shortage_bound} より少なくはならない。これが最小かは不明")
    print(f"✓ wrote {args.out}")
    print(f"  最低人数を割るタスク × コマ: {plan.shortages}({proof})")
    if plan.shortages > plan.fewest:
        far = run_hard_checks(schema, shift, constraints).far_short
        print(f"    1つの業務に不足が集まらないように分けた(集めてよければ {plan.fewest} まで減る)。"
              f"最低人数の半分に届かないのは {far[0]}、8割に届かないのは {far[1]}")
    more, where = shortages_by_meals(schema, constraints, plan, args.time_limit)
    if more:
        print(f"    うち、食事を優先したために増えた分: {more}")
        print("    食事の間に人が足りない業務: " + "、".join(where))
    if people := [c for c in constraints if c.type in PEOPLE_TYPES]:
        checked = run_hard_checks(schema, shift, people)
        names = {p.person_id: p.name for p in schema.people}
        by_rule = defaultdict(list)
        for v in checked.violations + checked.unmet_wishes:
            by_rule[v.constraint_id].append(re.sub(r"\w+", lambda m: names.get(m[0], m[0]), v.message))
        broken = [xs[0] + (f" ほか{len(xs) - 1}件" if len(xs) > 1 else "") for xs in by_rule.values()]
        print(f"  誰を入れるかの決まり: {len(people)}件中 {len(people) - len(broken)}件を守れた")
        for text in broken[:10]:
            print(f"    守れていない: {text}")
        if len(broken) > 10:
            print(f"    …ほか{len(broken) - 10}件")
    if orphans := [t for t in schema.tasks if any(c.type == "level_fit" and c.params["task_id"] == t.task_id
                                                 and c.params["owner_bureau"] not in schema.bureaus for c in constraints)]:
        print("  管轄局が名簿にないので、誰も割り当てられない業務: "
              + "、".join(f"{t.name}({t.owner_bureau})" for t in orphans))
    if waiting := [t for t in schema.tasks if schema.is_undecided(t)
                   and not any(a.task_id == t.task_id for a in shift)]:
        print("  人数が未定なので、誰も割り当てていない業務: " + "、".join(t.name for t in waiting))
    if guessed := [t for t in schema.tasks if t.staff_from_past]:
        ctx = EvalContext(schema, shift)
        placed = {t.task_id: [len(ctx.members.get((t.task_id, s), ())) for s in ctx.active_slots(t)]
                  for t in guessed}
        print("  過去の実績を仮の人数にした業務: " + "、".join(
            f"{t.name}(目安{t.opt_staff}名、割り当て{min(n)}〜{max(n)}名)"
            for t in guessed if (n := placed[t.task_id])))
    rest = summarize_rest(schema, shift)
    by_bureau = "、".join(f"{b} {n}名" for b, n in rest.overworked.most_common())
    print(f"  休憩を決められた回数取れた人: {rest.targets}名中 {rest.rested}名")
    print(f"  1時間以上の休みなしに、連続稼働の上限を超える人: {rest.overworked.total()}名"
          + (f"({by_bureau})" if by_bureau else ""))


if __name__ == "__main__":
    main()
