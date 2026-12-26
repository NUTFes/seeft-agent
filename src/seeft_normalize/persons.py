"""PERSON 正規化: 名簿CSV → Person[]。

DESIGN.md「正規化ルール / PERSON」「役職(備考・部門)の抽出」準拠。
- 名前: 全角空白→半角、person_idは連番(同名対策で名前を主キーにしない)
- 部門: [・、,，\\s]+ で分割し affiliations 配列化(役職トークンは除く)
- 検便/車/免許: 三値化(TRUE/FALSE/空→None)
- 性別/テント: enum化
- 役職: 備考と部門の両方から拾う。年度プレフィックス(43rd/45th)を分離し、
  現職ロールのみ is_current_lead に数える
"""

from __future__ import annotations

import re

import pandas as pd

from .schema import Gender, Person, TentSkill

_SPLIT = re.compile(r"[・、,，\s]+")
CURRENT_YEAR = 44  # 44th が現役。それ未満=旧、それ超=次期
_YEAR_PREFIX = re.compile(r"^\d+(?:st|nd|rd|th)")
_ROLE_TOKEN = re.compile(
    r"^(?:(?P<year>\d+)(?:st|nd|rd|th))?"
    r"(?:(?:総務|企画|制作|渉外|情報|財務)局?)?"
    r"(?P<role>副?委員長|副?局長|部門長)$"
)


def _tristate(v) -> bool | None:
    if v is None or (isinstance(v, float)) or pd.isna(v):
        return None
    s = str(v).strip().upper()
    if s == "TRUE":
        return True
    if s == "FALSE":
        return False
    return None


def _norm_name(v: str) -> str:
    # 全角空白→半角、前後trim、連続空白を1つに
    return re.sub(r"\s+", " ", str(v).replace("\u3000", " ")).strip()


def _gender(v) -> Gender | None:
    if v is None or pd.isna(v):
        return None
    s = str(v).strip()
    return {"男性": Gender.male, "女性": Gender.female}.get(s)


def _tent(v) -> TentSkill:
    if v is None or pd.isna(v):
        return TentSkill.unknown
    return {
        "指示できる": TentSkill.can_direct,
        "指示されればできる": TentSkill.can_if_directed,
        "できない": TentSkill.cannot,
    }.get(str(v).strip(), TentSkill.unknown)


def _tokens(v) -> list[str]:
    if v is None or pd.isna(v):
        return []
    return [t.strip() for t in _SPLIT.split(str(v)) if t.strip()]


def _parse_role_token(token: str) -> tuple[int | None, str] | None:
    """役職トークンを (年度 or None, 役職名) に分解する。役職でなければ None。

    「渉外局長」のような局名+役職は、役職部分(局長)だけを取り出す。
    """
    m = _ROLE_TOKEN.match(token)
    if not m:
        return None
    return (int(m["year"]) if m["year"] else None), m["role"]


def _parse_affiliations(dept) -> tuple[list[str], list[str]]:
    """部門列を (所属部門, 役職トークン) に分ける。

    affiliations はレベル判定(L2/L3)の集合演算に使うため、役職は含めない。
    """
    affiliations: list[str] = []
    role_tokens: list[str] = []
    for tok in _tokens(dept):
        (role_tokens if _parse_role_token(tok) else affiliations).append(tok)
    return affiliations, role_tokens


def _parse_roles(remark, dept_role_tokens: list[str]) -> dict:
    """備考列と、部門列から取り出した役職トークンからロール情報を作る。"""
    out = {
        "role": [],
        "is_current_lead": False,
        "is_alumni_lead": False,
        "is_next_lead": False,
        "remark_raw": None,
    }
    remark_tokens = _tokens(remark)
    if remark_tokens:
        out["remark_raw"] = str(remark).strip()

    for tok in remark_tokens + dept_role_tokens:
        parsed = _parse_role_token(tok)
        if parsed is None:
            # 備考にある役職以外の語。年度付きは現職ロールに数えない
            if not _YEAR_PREFIX.match(tok) and tok not in out["role"]:
                out["role"].append(tok)
            continue
        year, role = parsed
        if year is not None and year < CURRENT_YEAR:
            out["is_alumni_lead"] = True
        elif year is not None and year > CURRENT_YEAR:
            out["is_next_lead"] = True
        else:  # 年度表記なし、または現年度 = 現職
            out["is_current_lead"] = True
            if role not in out["role"]:
                out["role"].append(role)
    return out


def normalize_persons(roster_csv: str) -> list[Person]:
    # ヘッダは2行目(1行目は注意書き)
    df = pd.read_csv(roster_csv, skiprows=1, dtype=str)
    df = df[df["名前"].notna()].reset_index(drop=True)

    people: list[Person] = []
    for i, row in df.iterrows():
        affiliations, dept_role_tokens = _parse_affiliations(row.get("部門"))
        roles = _parse_roles(row.get("備考"), dept_role_tokens)
        grade = (row.get("学年") or None)
        grade = grade.strip() if isinstance(grade, str) else None
        person = Person(
            person_id=f"P{i + 1:03d}",
            name=_norm_name(row["名前"]),
            bureau=str(row["局"]).strip(),
            affiliations=affiliations,
            grade=grade,
            course=(str(row["課程"]).strip() if pd.notna(row.get("課程")) else None),
            is_rookie=(_tristate(row.get("新入生")) is True),
            is_grad=(grade.startswith("M") if grade else False),
            health_check=_tristate(row.get("検便")),
            has_car=_tristate(row.get("車")),
            license=_tristate(row.get("準中型免許")),
            gender=_gender(row.get("性別")),
            tent_skill=_tent(row.get("テント")),
            ext_groups=([str(row["参加団体"]).strip()] if pd.notna(row.get("参加団体")) and str(row.get("参加団体")).strip() else []),
            **roles,
        )
        people.append(person)
    return people
