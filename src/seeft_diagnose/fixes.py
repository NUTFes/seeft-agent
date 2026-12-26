"""委員の回答を、中間スキーマに反映する。元の CSV は変えない。

    [{"task_id": "T148", "min_staff": 3, "reason": "総務局に確認。3名で回る"}]

最低人数だけを下げたときのように、書かなかった項目は元の値のまま残る。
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
    min_staff: int | None = Field(default=None, ge=0)
    opt_staff: int | None = Field(default=None, ge=0)
    max_staff: int | None = Field(default=None, ge=0)
    level: int | None = Field(default=None, ge=1, le=3)
    owner_bureau: str | None = None
    start_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    end_time: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")


def load_fixes(path: str | Path) -> list[Fix]:
    return TypeAdapter(list[Fix]).validate_python(
        json.loads(Path(path).read_text(encoding="utf-8")))


def apply_fixes(schema: IntermediateSchema, fixes: list[Fix]) -> IntermediateSchema:
    """元の schema は変えない。反映した内容は meta["rule_fixes"] に残す。"""
    tasks = {t.task_id: t for t in schema.tasks}
    log = list(schema.meta.get("rule_fixes", []))
    for f in fixes:
        if f.task_id not in tasks:
            raise ValueError(f"修正の task_id が対象のタスクにない: {f.task_id}")
        changes = f.model_dump(exclude={"task_id", "reason"}, exclude_none=True)
        if not changes:
            raise ValueError(f"{f.task_id}: 変更する項目がない")
        t = tasks[f.task_id]
        new = t.model_copy(update=changes)
        staff = [x for x in (new.min_staff, new.opt_staff, new.max_staff) if x is not None]
        if staff != sorted(staff):
            raise ValueError(f"{f.task_id}: 最低・適性・最大の大小が逆になる: {staff}")
        if changes.keys() & {"min_staff", "opt_staff", "max_staff"}:
            new.staff_raw = {**t.staff_raw, "fixed": None}  # 確認済みなので、もう聞かない
        tasks[f.task_id] = new
        log.append({"task_id": f.task_id, "reason": f.reason,
                    "from": {k: getattr(t, k) for k in changes}, "to": changes})
    return schema.model_copy(update={
        "tasks": [tasks[t.task_id] for t in schema.tasks],
        "meta": {**schema.meta, "rule_fixes": log}})
