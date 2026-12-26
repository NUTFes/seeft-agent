"""制約違反の型。

REPAIR.md の Diagnostic は、この Violation に caused_by(どの編集が原因か)を足したもの。
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Severity(str, Enum):
    error = "error"      # hardness=hard
    warning = "warning"  # hardness=soft


class Violation(BaseModel):
    constraint_id: str
    type: str
    severity: Severity = Severity.error
    cells: list[tuple[str, str]] = Field(default_factory=list)  # (person_id, slot_id)
    # 0名配置の人数不足は該当セルがないため、場所を task_id と slot_id で示す
    task_id: Optional[str] = None
    slot_id: Optional[str] = None
    soft_delta: Optional[float] = None
    message: str
