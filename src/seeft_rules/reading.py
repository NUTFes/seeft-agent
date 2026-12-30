"""日本語のルールを読み取った結果の形式。LLM にはこの形の JSON を出させる。

同じ内容の書き方が2つ以上あると採点できないので、1つに決めてある。
- 局の制限(レベル2・3)は、member で書く。「担当局だけ」= bureau:担当局 が all
- 長さはコマ数ではなく分で書く
- 弱い言い方(できれば・なるべく・可能なら・ほしい・望ましい)は、member と person では strength: soft、
  人数では bound: opt にする
- 上限か下限か書かれていない人数(「他局員：4人」)は、推測せず bound: stated にする

ソルバーがまだ扱えない条件(member の多くと person、時間帯ごとの人数)も含む。実際の備考の
ほとんどが、それを書いているため。
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from seeft_normalize.schema import IntermediateSchema
from seeft_normalize.slots import TIME_TO_INDEX

OTHER = "bureau:他局"  # 業務の担当局でない局
FLAGS = {"rookie": "新入生", "car": "車を出せる人", "license": "準中型免許のある人",
         "health_check": "検便を出した人", "tent": "テントを立てられる人"}
GENDERS = {"gender:男性", "gender:女性"}
GRADES = {f"grade:{g}" for g in ("B1", "B2", "B3", "B4", "M1", "M2", "D1", "D2", "D3")}
ROLES = {f"role:{r}" for r in ("委員長", "副委員長", "局長", "副局長", "部門長")}

Time = Annotated[str, Field(pattern=r"^([01]\d|2[0-4]):(00|15|30|45)$")]


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Timed(_Rule):
    start: Time | None = None  # 省略 = 業務の始めから
    end: Time | None = None    # 省略 = 業務の終わりまで

    @model_validator(mode="after")
    def _order(self):
        if self.start and self.end and self.start >= self.end:
            raise ValueError("start は end より前にする")
        return self


class Staff(_Timed):
    """業務の人数。"""
    type: Literal["staff"]
    task_id: str
    bound: Literal["min", "opt", "max", "exact", "stated"]
    n: int = Field(ge=0)


class Member(_Timed):
    """どんな人を何人入れるか。who は、どれか1つに当てはまればよい。"""
    type: Literal["member"]
    task_id: str
    who: list[str] = Field(min_length=1)
    bound: Literal["all", "none", "min", "max", "exact", "stated"]  # all = 全員がそう、none = 入れない
    n: int | None = Field(default=None, gt=0)
    strength: Literal["hard", "soft"] = "hard"

    @model_validator(mode="after")
    def _number(self):
        if (self.n is None) != (self.bound in ("all", "none")):
            raise ValueError("n は、bound が all・none のときは書かず、ほかでは書く")
        return self


class PersonRule(_Timed):
    """特定の人を入れるか。all = 全員、any = 少なくとも1人、none = 入れない。"""
    type: Literal["person"]
    task_id: str | None = None  # 省略 = すべての業務(none のときだけ)
    people: list[str] = Field(min_length=1)
    bound: Literal["all", "any", "none"]
    strength: Literal["hard", "soft"] = "hard"

    @model_validator(mode="after")
    def _which_task(self):
        if self.task_id is None and self.bound != "none":
            raise ValueError("task_id を省略できるのは、bound が none のときだけ")
        return self


class Meal(_Rule):
    """1人が1回の食事に使う時間。"""
    type: Literal["meal"]
    task_id: str
    minutes: int = Field(gt=0, multiple_of=15)


class Break(_Rule):
    """1人がとる休憩。"""
    type: Literal["break"]
    minutes: int = Field(gt=0, multiple_of=15)  # 1回の長さ
    times: int = Field(gt=0)


class Continuous(_Rule):
    """休まずに続けて働く時間の上限。"""
    type: Literal["continuous"]
    max_minutes: int = Field(gt=0, multiple_of=15)


class Stint(_Rule):
    """1つの業務に続けて入る時間の下限。"""
    type: Literal["stint"]
    min_minutes: int = Field(gt=0, multiple_of=15)


Rule = Annotated[Union[Staff, Member, PersonRule, Meal, Break, Continuous, Stint],
                 Field(discriminator="type")]


class Reading(_Rule):
    """1つの文を読み取った結果。割り当てのルールでなければ、すべて空にする。"""
    rules: list[Rule] = Field(default_factory=list)
    cannot: list[str] = Field(default_factory=list)     # ルールだが、上の形式では表せないこと
    questions: list[str] = Field(default_factory=list)  # 委員に聞かないと決められないこと


_READING = TypeAdapter(Reading)


def known_who(schema: IntermediateSchema) -> set[str]:
    return {f"bureau:{b}" for b in schema.bureaus} | {OTHER, *FLAGS, *GENDERS, *GRADES, *ROLES} | {
        f"dept:{d}" for p in schema.people for d in p.affiliations}


def parse_reading(raw, schema: IntermediateSchema) -> tuple[Reading | None, list[str]]:
    """(結果, 誤りの一覧)。誤りは全部集める。まとめて LLM に返し、直させるため。"""
    try:
        reading = raw if isinstance(raw, Reading) else _READING.validate_python(raw)
    except ValidationError as e:
        return None, [f"{'.'.join(map(str, x['loc'])) or '全体'}: {x['msg']}" for x in e.errors()]
    tasks, people, who = ({t.task_id for t in schema.tasks}, {p.person_id for p in schema.people},
                          known_who(schema))
    errors = []
    for i, r in enumerate(reading.rules):
        if (tid := getattr(r, "task_id", None)) is not None and tid not in tasks:
            errors.append(f"rules.{i}: task_id「{tid}」は業務の一覧にない")
        for label, given, known in [("people", getattr(r, "people", []), people),
                                    ("who", getattr(r, "who", []), who)]:
            errors += [f"rules.{i}: {label}「{x}」は使えない" for x in given if x not in known]
        for t in (getattr(r, "start", None), getattr(r, "end", None)):
            if t and t != "24:00" and t not in TIME_TO_INDEX:
                errors.append(f"rules.{i}: 時刻「{t}」は 06:00〜24:00 の外")
    return (None if errors else reading), errors


# ---- 人が読むための文 ---------------------------------------------------------

def _who(w: str, owner: str | None) -> str:
    if w == OTHER:
        return "他局の人"
    if w == f"bureau:{owner}":
        return f"担当局({owner})の人"
    return FLAGS.get(w) or f"{w.split(':', 1)[1]}の人"


def describe(rule: Rule, schema: IntermediateSchema) -> str:
    task = next((t for t in schema.tasks if t.task_id == getattr(rule, "task_id", None)), None)
    head = f"「{task.name}」" if task else "全業務"
    if (start := getattr(rule, "start", None)) or getattr(rule, "end", None):
        head += f" {start or '始め'}〜{rule.end or '終わり'}"
    soft = "(できれば)" if getattr(rule, "strength", "hard") == "soft" else ""
    count = {"min": "{}人以上", "max": "{}人まで", "exact": "ちょうど{}人", "opt": "{}人が適性",
             "stated": "{}人(上限か下限か書かれていない)"}
    match rule:
        case Staff():
            return f"{head}: {count[rule.bound].format(rule.n)}"
        case Member():
            who = "か".join(_who(w, task.owner_bureau if task else None) for w in rule.who)
            how = {"all": "だけにする", "none": "は入れない"}.get(rule.bound)
            return f"{head}: {who}{how or 'を' + count[rule.bound].format(rule.n)}{soft}"
        case PersonRule():
            join, how = {"all": ("と", "を入れる"), "any": ("か", "を少なくとも1人入れる"),
                         "none": ("と", "を入れない")}[rule.bound]
            return f"{head}: {join.join(rule.people)}{how}{soft}"
        case Meal():
            return f"{head}: 1人{rule.minutes}分"
        case Break():
            return f"全員: {rule.minutes}分の休憩を{rule.times}回"
        case Continuous():
            return f"全員: 続けて働くのは{rule.max_minutes}分まで"
        case Stint():
            return f"全員: 1つの業務に{rule.min_minutes}分以上続けて入る"
