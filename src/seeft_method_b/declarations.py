"""LLM が出力する CONSTRAINT の JSON 宣言を検証する。

間違いは1件目で止めずに全部集める。まとめて LLM に返し、直させるため。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from seeft_eval.config import (
    BreakFairnessParams, BreakParams, FatigueParams, StintParams, WarpParams, WishParams)
from seeft_eval.context import EvalContext
from seeft_eval.member_rules import MemberParams, known_who
from seeft_eval.people_rules import PersonParams
from seeft_normalize.schema import Constraint, Hardness, IntermediateSchema, Task


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoParams(_Params):
    pass


class StaffParams(_Params):
    task_id: str
    n: int = Field(ge=0)


class LevelFitParams(_Params):
    task_id: str
    level: Literal[2, 3]
    owner_bureau: str


class MealParams(_Params):
    task_id: str
    slots: int = Field(gt=0)  # 1人が使うコマ数


# type → params の型。1日を通した人の動きに関わるもの(roster.py が扱う)。採点と同じ型を使う
ROSTER_PARAMS: dict[str, type[BaseModel]] = {
    "wish": WishParams,
    "break": BreakParams,
    "warp": WarpParams,
    "handover": NoParams,
    "load_balance": NoParams,
    "fatigue": FatigueParams,
    "break_fairness": BreakFairnessParams,
    "stint": StintParams,
}
# 扱える type → params の型
PARAMS: dict[str, type[BaseModel]] = {
    "uniqueness": NoParams,
    "availability": NoParams,
    "staff_min": StaffParams,
    "staff_max": StaffParams,
    "staff_opt": StaffParams,
    "level_fit": LevelFitParams,
    "meal": MealParams,
    "person": PersonParams,
    "member": MemberParams,
    **ROSTER_PARAMS,
}
HARD_ONLY = {"uniqueness", "availability", "staff_max", "level_fit", "meal"}
SOFT_ONLY = {"staff_opt", *ROSTER_PARAMS}


def staffed_tasks(ctx: EvalContext, constraints: Iterable[Constraint]) -> list[Task]:
    """人を割り当てるタスク。休憩などの状態の語と食事は、別に扱うので含まない。

    何人必要か分からないタスクは、宣言で人数か入れる人が決められていない限り除く。除かないと
    「何人でもよい」という扱いになり、必要のない人まで入ってしまう。
    """
    decided = {c.params["task_id"] for c in constraints if c.params.get("task_id") and (
        c.type.startswith("staff_") or (c.type == "person" and c.params["bound"] != "none"))}
    return [t for t in ctx.tasks.values()
            if t.name not in ctx.status_words and t.task_id not in ctx.meals
            and (t.task_id not in ctx.undecided or t.task_id in decided)]


class DeclarationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("制約の宣言に誤りがある:\n" + "\n".join(f"- {e}" for e in errors))


def parse_declarations(items: Iterable[dict | Constraint],
                       schema: IntermediateSchema) -> list[Constraint]:
    tasks = {t.task_id: t for t in schema.tasks}
    bureaus = schema.bureaus
    people, terms = {p.person_id for p in schema.people}, known_who(schema)
    out: list[Constraint] = []
    errors: list[str] = []
    seen: set[str] = set()
    seen_types: set[str] = set()
    for i, item in enumerate(items, start=1):
        try:
            c = item if isinstance(item, Constraint) else Constraint.model_validate(item)
        except ValidationError as e:
            errors += _describe(f"{i}件目", e)
            continue
        label = f"{i}件目({c.constraint_id})"
        if c.constraint_id in seen:
            errors.append(f"{label}: constraint_id が重複している")
        seen.add(c.constraint_id)
        if c.type not in PARAMS:
            errors.append(f"{label}: type「{c.type}」は扱えない。使えるのは {', '.join(PARAMS)}")
            continue
        if c.type in ROSTER_PARAMS and c.type in seen_types:
            errors.append(f"{label}: {c.type} の宣言は1件だけにする")
        seen_types.add(c.type)
        if c.weight < 0:
            errors.append(f"{label}: weight は0以上にする")
        if c.type in HARD_ONLY and c.hardness != Hardness.hard:
            errors.append(f"{label}: {c.type} は hard で宣言する")
        if c.type in SOFT_ONLY and c.hardness != Hardness.soft:
            errors.append(f"{label}: {c.type} は soft で宣言する")
        try:
            params = PARAMS[c.type].model_validate(c.params)
        except ValidationError as e:
            errors += _describe(label, e)
            continue
        if getattr(params, "task_id", None) not in tasks.keys() | {None}:
            errors.append(f"{label}: task_id「{params.task_id}」は対象のタスクにない")
        errors += [f"{label}: people「{x}」は名簿にない" for x in getattr(params, "people", []) if x not in people]
        errors += [f"{label}: who「{x}」は使えない" for x in getattr(params, "who", []) if x not in terms]
        # タスクマスタの管轄が名簿にないときは、担当できる人がいない業務として解く。
        # 1件の書き間違いで、全体が作れなくなるのを防ぐため
        task = tasks.get(getattr(params, "task_id", None))
        if getattr(params, "owner_bureau", None) not in bureaus | {None, task and task.owner_bureau}:
            errors.append(f"{label}: owner_bureau「{params.owner_bureau}」は名簿にない")
        out.append(c)
    if errors:
        raise DeclarationError(errors)
    return out


def _describe(label: str, e: ValidationError) -> list[str]:
    return [f"{label}: {'.'.join(map(str, x['loc'])) or '全体'} - {x['msg']}" for x in e.errors()]
