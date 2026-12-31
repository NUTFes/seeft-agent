"""中間スキーマ定義(DESIGN.md「中間スキーマ設計」準拠)。

5エンティティ PERSON / TASK / SLOT / ASSIGNMENT / AVAILABILITY に加え、
CONSTRAINT を将来用に定義しておく。三値は Optional[bool](None=unknown)で表現。
"""

from __future__ import annotations

import re
from enum import Enum
from functools import lru_cache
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


# ---- 局 -----------------------------------------------------------------------

@lru_cache(maxsize=None)
def split_bureaus(bureau: str) -> tuple[str, ...]:
    """「渉外局, 情報局」のような兼任を分ける。"""
    return tuple(dict.fromkeys(b for x in re.split(r"[・、,，]", bureau) if (b := x.strip())))


def belongs(bureau: str, owner: str | None) -> bool:
    """局の欄が bureau の人は、owner が管轄する業務の担当局の人か。兼任なら、どの局についても担当とみなす。"""
    return owner in split_bureaus(bureau)


# ---- エンティティ -----------------------------------------------------------

class Person(BaseModel):
    person_id: str
    name: str
    bureau: str  # 兼任は「渉外局, 情報局」。担当局の人かどうかは、文字を比べずに belongs で見る
    affiliations: list[str] = Field(default_factory=list)
    dept_raw: Optional[str] = None  # 名簿の「部門」のまま(役職も含む)。シフト表に書き戻す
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


class PastStaff(BaseModel):
    """過去の実際のシフトで、その業務に入っていた人数。"""
    source: str                  # 44th など
    typical: int                 # 登録された時間帯での中央値。誰もいないか、時刻が空欄なら0
    seen: int = 0                # 人がいたコマだけの中央値
    start: Optional[str] = None  # 人がいた時間。typical が0でなければ、登録された時間帯の中
    end: Optional[str] = None
    outside: bool = False        # 登録された時間帯には誰もおらず、違う時間にいた

    def __str__(self) -> str:
        if not self.seen:
            return f"{self.source}の実際のシフトには、誰も入っていない"
        where = "登録と違う時間の" if self.outside else ""
        return (f"{self.source}の実際のシフトでは、{where}{self.start}〜{self.end}に"
                f"{self.typical or self.seen}名(中央値)が入っていた")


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
    past_staff: Optional[PastStaff] = None  # 人数の決まっていない業務だけに付く
    staff_from_past: bool = False  # 適性人数は過去の実績で、まだ確認していない
    meet_place: Optional[str] = None
    work_place: Optional[str] = None
    meal_slots: Optional[int] = None  # 食事だけ。1人が使うコマ数(None = 全体の既定)
    remark_raw: Optional[str] = None
    detail_raw: Optional[str] = None  # 「タスク内容」。人選の決まりが書かれていることがある
    color: Optional[str] = None  # シフト表での背景色(#RRGGBB)

    @property
    def notes(self) -> str:
        """備考とタスク内容。人の決まりは、どちらにも書かれている。"""
        return " / ".join(dict.fromkeys(filter(None, (self.remark_raw, self.detail_raw))))

    @property
    def staff_word(self) -> Optional[str]:
        """人数の欄にある、数にできない語(気合い など)。"""
        if any(n is not None for n in (self.min_staff, self.opt_staff, self.max_staff)):
            return None
        return next((v for k in ("opt", "min", "max") if (v := self.staff_raw.get(k))), None)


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


# meta に指定がないときの既定
STATUS_WORDS = frozenset({"休憩", "院講待機"})
MEAL_WORDS = ("食事", "朝食", "昼食", "夕食", "夜食")
MEAL_SLOTS = 2  # 1人が1回の食事に使うコマ数(30分)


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
    def bureaus(self) -> set[str]:
        """名簿にある局。兼任の人は、それぞれの局に分ける。"""
        return {b for p in self.people for b in split_bureaus(p.bureau)}

    @property
    def status_words(self) -> set[str]:
        """タスクマスタにもあるが、タスクではなく状態(休憩・待機)として扱う語。"""
        return set(self.meta.get("status_words", STATUS_WORDS))

    def is_meal(self, task: Task) -> bool:
        """食事か。マスタではタスクだが、仕事ではなく、全員が1回ずつ取るものとして扱う。

        「朝 食事 (1日目)」のように、末尾のかっこを除いて食事の語で終わるもの。
        「夜ご飯準備」や「食事配布」は仕事なので含まない。
        """
        name = re.sub(r"\s*[((][^()()]*[))]\s*$", "", task.name).strip()
        return name.endswith(tuple(self.meta.get("meal_words", MEAL_WORDS)))

    def is_undecided(self, task: Task) -> bool:
        """何人必要か分からない業務か。人数が決まるまで、誰も割り当てない。"""
        return (task.min_staff is None and task.opt_staff is None and task.max_staff is None
                and task.name not in self.status_words and not self.is_meal(task))

    def meal_slots(self, task: Task) -> int:
        """その食事に1人が使うコマ数。"""
        return task.meal_slots or self.meta.get("meal_slots", MEAL_SLOTS)

    def without_reference(self) -> "IntermediateSchema":
        """参照シフトを除いた、方式A/Bへの入力。答えが見えた状態で解かせないため。"""
        return self.model_copy(update={"assignments": []})
