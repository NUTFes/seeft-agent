"""シフト表を採点し、(hard違反件数, softスコア, 参照一致度) の三つ組で報告する。

    uv run python -m seeft_eval.report 中間スキーマJSON [--shift シフトJSON] [--out 結果JSON]

--shift を省略すると、参照シフト(中間スキーマの assignments)を自己採点する。
シフト JSON は、Assignment の配列か、それを assignments に持つオブジェクト。
手で直したセル(固定)は pinned に [人, コマ] の配列で持つ。採点には使わない。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from pathlib import Path

from pydantic import BaseModel, TypeAdapter

from seeft_normalize.schema import Assignment, IntermediateSchema

from .config import DEFAULT_CONFIG, ScoringConfig, load_config
from .fidelity import FidelityResult, run_fidelity
from .hard_checks import HardCheckResult, run_hard_checks
from .soft_scores import SoftScoreResult, run_soft_scores


class EvalReport(BaseModel):
    hard: HardCheckResult
    soft: SoftScoreResult
    fidelity: FidelityResult
    reference_hard_counts: dict[str, int] | None  # 比較の基準。参照シフトがない年は None

    @property
    def triple(self) -> tuple[int, float, float | None]:
        return self.hard.total, self.soft.score, self.fidelity.cell_match


def evaluate(schema: IntermediateSchema, assignments: Iterable[Assignment],
             config: ScoringConfig | None = None) -> EvalReport:
    """assignments を採点する。参照シフトには schema.assignments を使う。"""
    assignments = list(assignments)
    return EvalReport(
        hard=run_hard_checks(schema, assignments),
        soft=run_soft_scores(schema, assignments, config),
        fidelity=run_fidelity(schema, assignments, schema.assignments),
        reference_hard_counts=run_hard_checks(schema, schema.assignments).counts
        if schema.assignments else None)


def _percent(x: float | None) -> str:
    return "比較できるセルなし" if x is None else f"{x:.1%}"


def format_report(r: EvalReport) -> str:
    hard, soft, fid = r.hard, r.soft, r.fidelity
    ref = r.reference_hard_counts

    def versus(n: int, base: int, width: int = 0) -> str:
        return f"参照 {base:{width}}" + ("件、" if not width else "  ") + f"差 {n - base:+d}"

    # hard 違反があるシフトは不成立なので、soft は参考値として括弧に入れる(SCORING.md §4.1)
    score = f"{soft.score:.1f}" if hard.feasible else f"({soft.score:.1f})"
    lines = [
        f"hard違反 {hard.total}件 / soft {score} / 参照一致度 {_percent(fid.cell_match)}",
        "",
        f"hard違反: {hard.total}件"
        + (f"({versus(hard.total, sum(ref.values()))})" if ref else "(参照シフトなし)"),
        *(f"  {t:13}{n:6}" + (f"  {versus(n, ref[t], 5)}" if ref else "")
          for t, n in hard.counts.items()),
        *(f"  {t:13}未評価  {reason}" for t, reason in hard.not_evaluated.items()),
        *([f"  staff_min の内訳: 最低人数の半分に届かない {hard.far_short[0]}、8割に届かない {hard.far_short[1]}"]
          if hard.far_short else []),
        f"  参考: 稼働時間外の割り当て {hard.assigned_outside_window}、"
        f"対象外タスクの割り当て {hard.assigned_out_of_scope}",
        *([f"  参考: 守れていない「できれば」の決まり {len(hard.unmet_wishes)}"] if hard.unmet_wishes else []),
        "",
        f"softスコア: {score} / 100(設定 {soft.config_hash})",
        *(f"  {i.constraint_id} {i.type:15}{i.points:5.1f} /{i.weight:3g}"
          f"  充足度 {i.satisfaction:.3f}  対象 {i.n}" for i in soft.items),
        "",
        f"参照一致度: {_percent(fid.cell_match)}({fid.matched} / {fid.compared}セル)",
        f"  参照の仕事セルのうち比べられた割合: {_percent(fid.coverage)}",
    ]
    return "\n".join(lines)


def load_shift(path: str | Path) -> list[Assignment]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        if "assignments" not in data:
            raise ValueError(f"{path} に assignments がない")
        data = data["assignments"]
    return TypeAdapter(list[Assignment]).validate_python(data)


def load_pins(path: str | Path) -> set[tuple[str, str]]:
    """手で直したセルの (person_id, slot_id)。固定のないファイルなら空。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {(pid, sid) for pid, sid in data.get("pinned", [])} if isinstance(data, dict) else set()


def save_shift(path: str | Path, shift: Iterable[Assignment], pins: Iterable[tuple[str, str]]) -> None:
    Path(path).write_text(json.dumps({
        "assignments": [a.model_dump(mode="json") for a in shift],
        "pinned": sorted(map(list, pins))}, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="正規化レイヤーが出力した中間スキーマ JSON")
    ap.add_argument("--shift", help="採点するシフト JSON。省略時は参照シフト")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="scoring_config.yaml")
    ap.add_argument("--out", help="違反の一覧を含む結果 JSON の出力先")
    args = ap.parse_args()

    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    if not args.shift and not schema.assignments:
        ap.error("参照シフトがないので、採点するシフトを --shift で指定する")
    shift = load_shift(args.shift) if args.shift else schema.assignments
    r = evaluate(schema, shift, load_config(args.config))
    print(format_report(r))
    if args.out:
        Path(args.out).write_text(r.model_dump_json(indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
