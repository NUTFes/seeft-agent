"""方式B でシフトを作る。

    uv run python -m seeft_method_b.run 中間スキーマJSON --out シフトJSON [--declarations 宣言JSON]

--declarations を省略すると、タスクマスタの人数とレベルから宣言を作る(LLM は使わない)。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

from seeft_eval.hard_checks import build_hard_constraints
from seeft_normalize.schema import Assignment, Constraint, Hardness, IntermediateSchema

from .compiler import HeadcountPlan, plan_headcount
from .declarations import parse_declarations
from .roster import assign_people


def default_declarations(schema: IntermediateSchema) -> list[Constraint]:
    """評価と同じ hard 制約と、適性人数。"""
    return build_hard_constraints(schema) + [
        Constraint(constraint_id=f"S2:{t.task_id}", type="staff_opt", hardness=Hardness.soft,
                   params={"task_id": t.task_id, "n": t.opt_staff})
        for t in schema.tasks if t.opt_staff]


def generate_shift(schema: IntermediateSchema,
                   declarations: Iterable[dict | Constraint] | None = None,
                   time_limit: float = 5) -> tuple[list[Assignment], HeadcountPlan]:
    schema = schema.without_reference()  # 参照シフトが見えない状態で解く
    if declarations is None:
        declarations = default_declarations(schema)
    plan = plan_headcount(schema, parse_declarations(declarations, schema), time_limit)
    return assign_people(schema, plan), plan


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="正規化レイヤーが出力した中間スキーマ JSON")
    ap.add_argument("--out", required=True, help="シフトの出力先 JSON")
    ap.add_argument("--declarations", help="CONSTRAINT の配列の JSON")
    ap.add_argument("--time-limit", type=float, default=5, help="1コマ・1段階あたりの秒数")
    args = ap.parse_args()

    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    declarations = (json.loads(Path(args.declarations).read_text(encoding="utf-8"))
                    if args.declarations else None)
    shift, plan = generate_shift(schema, declarations, args.time_limit)
    Path(args.out).write_text(json.dumps(
        {"assignments": [a.model_dump(mode="json") for a in shift]}, ensure_ascii=False),
        encoding="utf-8")
    proof = ("これ以上は減らせない" if plan.shortages == plan.shortage_bound
             else f"下限は {plan.shortage_bound}、時間切れ")
    print(f"✓ wrote {args.out}({plan.seconds:.1f}秒)")
    print(f"  最低人数を割るタスク × コマ: {plan.shortages}({proof})")


if __name__ == "__main__":
    main()
