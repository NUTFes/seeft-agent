"""参照一致度(Fidelity)。SCORING.md §4.3 準拠。

較正と目安のための値で、低くても減点の理由にはしない。
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel

from seeft_normalize.schema import Assignment, IntermediateSchema

from .context import EvalContext


class FidelityResult(BaseModel):
    matched: int            # task_id が一致したセル(人 × コマ)
    compared: int           # 両方とも仕事が入っているセル
    reference_assigned: int  # 参照で仕事が入っているセル

    @property
    def cell_match(self) -> float | None:
        """一致率(0–1)。比べられるセルがなければ None。"""
        return self.matched / self.compared if self.compared else None

    @property
    def coverage(self) -> float | None:
        """参照の仕事セルのうち、比べられた割合。

        cell_match は、ほとんど空のシフトでも高くなりうるので、必ず並べて見る。
        """
        return self.compared / self.reference_assigned if self.reference_assigned else None


def run_fidelity(schema: IntermediateSchema, assignments: Iterable[Assignment],
                 reference: Iterable[Assignment]) -> FidelityResult:
    """次の参照セルは除く。

    - 対象(day × weather)にないタスクと、人数が未定のタスク: 方式側が割り当てられない
    - 適性人数に過去の実績を使ったタスク: 参照から写した人数なので、一致しても実力ではない
    """
    ctx = EvalContext(schema, assignments)
    usable = {tid for tid, t in ctx.tasks.items()
              if tid not in ctx.undecided and not t.staff_from_past}
    target = {cell: tasks for cell, tasks in EvalContext(schema, reference).tasks_by_cell.items()
              if tasks <= usable}
    both = target.keys() & ctx.tasks_by_cell.keys()
    return FidelityResult(
        matched=sum(target[cell] == ctx.tasks_by_cell[cell] for cell in both),
        compared=len(both), reference_assigned=len(target))
