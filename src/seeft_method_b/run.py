"""方式B でシフトを作る。

    uv run python -m seeft_method_b.run 中間スキーマJSON --out シフトJSON [--declarations 宣言JSON]

--declarations を省略すると、タスクマスタの人数とレベルから宣言を作る(LLM は使わない)。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

from seeft_eval.config import load_config
from seeft_eval.hard_checks import build_hard_constraints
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
    shift, plan = generate_shift(schema, declarations, args.time_limit, args.steps)
    Path(args.out).write_text(json.dumps(
        {"assignments": [a.model_dump(mode="json") for a in shift]}, ensure_ascii=False),
        encoding="utf-8")
    proof = ("これ以上は減らせない" if plan.shortages == plan.shortage_bound
             else f"下限は {plan.shortage_bound}、時間切れ")
    print(f"✓ wrote {args.out}")
    print(f"  最低人数を割るタスク × コマ: {plan.shortages}({proof})")
    rest = summarize_rest(schema, shift)
    by_bureau = "、".join(f"{b} {n}名" for b, n in rest.overworked.most_common())
    print(f"  休憩を決められた回数取れた人: {rest.targets}名中 {rest.rested}名")
    print(f"  1時間以上の休みなしに、連続稼働の上限を超える人: {rest.overworked.total()}名"
          + (f"({by_bureau})" if by_bureau else ""))


if __name__ == "__main__":
    main()
