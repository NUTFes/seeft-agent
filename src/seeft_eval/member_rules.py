"""どんな人を業務に入れるかの決まり(CONSTRAINT の type「member」)。部門・役職・学年・車・検便など。

params
- task_id: 業務
- who:     条件の一覧。どれか1つに当てはまればよい(書き方は known_who)
- bound:   all = 当てはまる人だけにする / none = 当てはまる人を入れない
           min・max・exact = 当てはまる人を、どの時間も n 人以上・n 人まで・ちょうど n 人
- start, end: 時間帯。省略すると業務の始めから終わりまで

名簿の欄が空欄の人は、当てはまるとみなさない。車があると決めつけると、当日に困るため。
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from seeft_normalize.schema import Gender, IntermediateSchema, Person, TentSkill, belongs
from seeft_normalize.source import name_key

TYPE = "member"
OTHER = "bureau:他局"  # 業務の担当局でない局
FLAGS = {"rookie": "新入生", "car": "車を出せる人", "license": "準中型免許のある人",
         "health_check": "検便を出した人", "tent": "テントを立てられる人"}
GENDERS = {"gender:男性", "gender:女性"}
GRADES = {f"grade:{g}" for g in ("B1", "B2", "B3", "B4", "M1", "M2", "D1", "D2", "D3")}
ROLES = {f"role:{r}" for r in ("委員長", "副委員長", "局長", "副局長", "部門長")}
# 所属や役職で挙げた人は、担当局の人だけの業務にも入れる(「部門員のみ」「部門長のみ」「他局の人を2人まで」)
ORGANIZATION = ("bureau:", "dept:", "role:")

_HAS = {
    "rookie": lambda p: p.is_rookie,
    "car": lambda p: p.has_car,
    "license": lambda p: p.license,
    "health_check": lambda p: p.health_check,
    # 「指示されればできる」人も、立てられるとみなす
    "tent": lambda p: p.tent_skill in (TentSkill.can_direct, TentSkill.can_if_directed),
}
_BLANK = {"car": lambda p: p.has_car is None, "license": lambda p: p.license is None,
          "health_check": lambda p: p.health_check is None, "tent": lambda p: p.tent_skill == TentSkill.unknown}


class MemberParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    who: list[str] = Field(min_length=1)
    bound: Literal["all", "none", "min", "max", "exact"]
    n: int | None = Field(default=None, gt=0)
    start: str | None = None
    end: str | None = None

    @model_validator(mode="after")
    def _consistent(self):
        if (self.n is None) != (self.bound in ("all", "none")):
            raise ValueError("n は、bound が all・none のときは書かず、ほかでは書く")
        if self.start and self.end and self.start >= self.end:
            raise ValueError("start は end より前にする")
        return self


def dept_key(name: str) -> str:
    """部門名の照合用。「国際団体」と「国際団体部門」を同じとみなす。"""
    return re.sub(r"部門員?$", "", name_key(name).casefold())


def departments(p: Person) -> list[str]:
    """所属部門。affiliations は空白でも分けてあるので、「Sweet Photato Contest」のような名前も足す。"""
    whole = [x.strip() for x in re.split(r"[・、,，]", p.dept_raw or "") if re.search(r"\S\s+\S", x)]
    return [d for d in dict.fromkeys([*whole, *p.affiliations]) if d != "未所属"]


def known_who(schema: IntermediateSchema) -> set[str]:
    """who に書ける条件。"""
    return {f"bureau:{b}" for b in schema.bureaus} | {OTHER, *FLAGS, *GENDERS, *GRADES, *ROLES} | {
        f"dept:{d}" for p in schema.people for d in departments(p)}


def matches(p: Person, who: list[str], owner: str | None) -> bool:
    """owner は業務の担当局。"""
    def one(w: str) -> bool:
        kind, _, value = w.partition(":")
        if w == OTHER:
            return not belongs(p.bureau, owner)
        if w in FLAGS:
            return bool(_HAS[w](p))
        return {"bureau": lambda: belongs(p.bureau, value),
                "dept": lambda: dept_key(value) in map(dept_key, departments(p)),
                "role": lambda: value in p.role,
                "grade": lambda: p.grade == value,
                "gender": lambda: p.gender == {"男性": Gender.male, "女性": Gender.female}.get(value)}[kind]()
    return any(map(one, who))


def blank(p: Person, who: list[str]) -> bool:
    """名簿の欄が空欄で、当てはまるか分からない人か。"""
    return any(w in _BLANK and _BLANK[w](p) for w in who)


def who_words(who: list[str]) -> list[str]:
    """条件を1つずつ「福利厚生部門」「新入生」のような語にする。"""
    grads = {g for g in GRADES if g[6] in "MD"}
    out = [*(w for w in who if w not in grads), "院生"] if grads <= set(who) else who
    return [FLAGS.get(w) or (re.sub(r"(部門)?$", "部門", w[5:], count=1) if w.startswith("dept:")
                             else w.split(":", 1)[-1]) for w in out]


def who_text(who: list[str]) -> str:
    """「福利厚生部門の人か新入生」のように、条件を文にする。"""
    return "か".join(w if w in {*FLAGS.values(), "院生"} else w + "の人" for w in who_words(who))
