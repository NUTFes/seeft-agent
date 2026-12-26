"""中間スキーマ定義(DESIGN.md「中間スキーマ設計」準拠)。

5エンティティ PERSON / TASK / SLOT / ASSIGNMENT / AVAILABILITY に加え、
CONSTRAINT を将来用に定義しておく。三値は Optional[bool](None=unknown)で表現。
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


# ---- enum 群 ----------------------------------------------------------------

class Gender(str, Enum):
    male = "male"
    female = "female"


class TentSkill(str, Enum):
    can_direct = "can_direct"          # 指示できる
    can_if_directed = "can_if_directed"  # 指示されればできる
    cannot = "cannot"                  # できない
    unknown = "unknown"                # 空


class Day(str, Enum):
    pre_pre = "準々備日"
    prep = "準備日"
    day1 = "1日目"
    day2 = "2日目"
    teardown = "片付け日"


class AssignStatus(str, Enum):
    assigned = "assigned"
    break_ = "break"
    standby = "standby"
    unavailable = "unavailable"
    unassigned = "unassigned"


class Hardness(str, Enum):
    hard = "hard"
    soft = "soft"


# ---- エンティティ -----------------------------------------------------------

class Person(BaseModel):
    person_id: str
    name: str
    bureau: str
    affiliations: list[str] = Field(default_factory=list)
    grade: Optional[str] = None
    course: Optional[str] = None
    is_rookie: bool = False
    is_grad: bool = False
    health_check: Optional[bool] = None  # 三値: None=未提出
    has_car: Optional[bool] = None
    license: Optional[bool] = None       # 準中型免許
    gender: Optional[Gender] = None
    tent_skill: TentSkill = TentSkill.unknown
    ext_groups: list[str] = Field(default_factory=list)
    role: list[str] = Field(default_factory=list)
    is_current_lead: bool = False
    is_alumni_lead: bool = False
    is_next_lead: bool = False
    is_rest_exempt: bool = False  # 名簿から判定できない休憩免除者(元執行部など)。手動で指定
    remark_raw: Optional[str] = None


class Task(BaseModel):
    task_id: str
    name: str
    owner_bureau: Optional[str] = None
    is_cross_bureau: bool = False  # 執行部/実行委員 = 局横断
    level: Optional[int] = None
    weather: list[str] = Field(default_factory=list)  # ["晴れ","雨"]
    day: Optional[str] = None
    start_time: Optional[str] = None  # HH:MM
    end_time: Optional[str] = None
    min_staff: Optional[int] = None
    opt_staff: Optional[int] = None
    max_staff: Optional[int] = None
    staff_raw: dict = Field(default_factory=dict)  # 元の min/opt/max 生値を保持
    meet_place: Optional[str] = None
    work_place: Optional[str] = None
    remark_raw: Optional[str] = None


class Slot(BaseModel):
    slot_id: str
    day: str
    index: int     # 0..71
    time: str      # HH:MM


class Assignment(BaseModel):
    person_id: str
    slot_id: str
    task_id: Optional[str] = None
    status: AssignStatus
    raw: Optional[str] = None  # 元セル値(デバッグ用)


class Availability(BaseModel):
    person_id: str
    slot_id: str
    available: bool
    reason: Optional[str] = None


class Constraint(BaseModel):
    constraint_id: str
    type: str
    hardness: Hardness
    weight: float = 1
    raw_text: Optional[str] = None
    params: dict = Field(default_factory=dict)


STATUS_WORDS = frozenset({"休憩", "院講待機"})  # meta に指定がないときの既定


class IntermediateSchema(BaseModel):
    """正規化レイヤーの最終成果物。両方式の共通入口。"""
    people: list[Person] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list)
    slots: list[Slot] = Field(default_factory=list)
    availability: list[Availability] = Field(default_factory=list)
    assignments: list[Assignment] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)
    meta: dict = Field(default_factory=dict)

    @property
    def status_words(self) -> set[str]:
        """タスクマスタにもあるが、タスクではなく状態(休憩・待機)として扱う語。"""
        return set(self.meta.get("status_words", STATUS_WORDS))

    def without_reference(self) -> "IntermediateSchema":
        """参照シフトを除いた、方式A/Bへの入力。答えが見えた状態で解かせないため。"""
        return self.model_copy(update={"assignments": []})
