"""委員の回答を、中間スキーマに反映する。元の CSV は変えない。

    [{"task_id": "T148", "min_staff": 3, "reason": "総務局に確認。3名で回る"}]

最低人数だけを下げたときのように、書かなかった項目は元の値のまま残る。
keep を true にすると「確認したが、今のままでよい」の意味になり、値は変えずに記録だけ残す。
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from seeft_normalize.schema import IntermediateSchema


class Fix(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    reason: str = Field(min_length=1)  # 誰が何を根拠に変えたかを残す
    keep: bool = False
    min_staff: int | None = Field(default=None, ge=0)
    opt_staff: int | None = Field(default=None, ge=0)
    max_staff: int | None = Field(default=None, ge=0)
    level: int | None = Field(default=None, ge=1, le=3)
    owner_bureau: str | None = None
    start_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    end_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    meal_slots: int | None = Field(default=None, ge=1)  # 食事の長さ(1コマ = 15分)


def cross_bureaus(schema: IntermediateSchema) -> set[str]:
    """局をまたぐ業務の管轄(執行部など)。"""
    return (set(schema.meta.get("cross_bureaus", ["執行部", "実行委員"]))
            | {t.owner_bureau for t in schema.tasks if t.is_cross_bureau and t.owner_bureau})


def last_answers(schema: IntermediateSchema) -> dict[str, dict]:
    """業務ごとの、最後に反映した回答。to が空なら「今のままでよい」。"""
    return {x["task_id"]: x["to"] for x in schema.meta.get("rule_fixes", [])}


def load_fixes(path: str | Path) -> list[Fix]:
    return TypeAdapter(list[Fix]).validate_python(
        json.loads(Path(path).read_text(encoding="utf-8")))


def apply_fixes(schema: IntermediateSchema, fixes: list[Fix]) -> IntermediateSchema:
    """元の schema は変えない。反映した内容は meta["rule_fixes"] に残す。"""
    tasks = {t.task_id: t for t in schema.tasks}
    log = list(schema.meta.get("rule_fixes", []))
    cross = cross_bureaus(schema)
    owners = cross | {p.bureau for p in schema.people}
    for f in fixes:
        if f.task_id not in tasks:
            raise ValueError(f"修正の task_id が対象のタスクにない: {f.task_id}")
        changes = f.model_dump(exclude={"task_id", "reason", "keep"}, exclude_none=True)
        if f.keep and changes:
            raise ValueError(f"{f.task_id}: keep なのに、変更する項目がある")
        if not f.keep and not changes:
            raise ValueError(f"{f.task_id}: 変更する項目がない")
        t = tasks[f.task_id]
        if f.meal_slots and not schema.is_meal(t):
            raise ValueError(f"{f.task_id}: 食事ではないのに、食事の長さがある")
        new = t.model_copy(update=changes)
        staff = [x for x in (new.min_staff, new.opt_staff, new.max_staff) if x is not None]
        if staff != sorted(staff):
            raise ValueError(f"{f.task_id}: 最低・適性・最大の大小が逆になる: {staff}")
        if "owner_bureau" in changes:
            if new.owner_bureau not in owners:
                raise ValueError(f"{f.task_id}: 知らない管轄: {new.owner_bureau}")
            new.is_cross_bureau = new.owner_bureau in cross
        if changes.keys() & {"min_staff", "opt_staff", "max_staff"}:
            new.staff_raw = {**t.staff_raw, "fixed": None}  # 確認済みなので、もう聞かない
        if f.keep or changes.keys() & {"min_staff", "opt_staff", "max_staff"}:
            new.staff_from_past = False
        tasks[f.task_id] = new
        log.append({"task_id": f.task_id, "reason": f.reason,
                    "from": {k: getattr(t, k) for k in changes}, "to": changes})
    return schema.model_copy(update={
        "tasks": [tasks[t.task_id] for t in schema.tasks],
        "meta": {**schema.meta, "rule_fixes": log}})
