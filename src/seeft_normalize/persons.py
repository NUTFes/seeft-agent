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
from collections import Counter
from pathlib import Path

import pandas as pd

from .schema import Gender, Person, TentSkill, split_bureaus
from .source import Issues, SourceFormat, clean, name_key, read_table

_SPLIT = re.compile(r"[・、,，\s]+")
_YEAR_PREFIX = re.compile(r"^\d+(?:st|nd|rd|th)")
_GRADE = re.compile(r"[BMD]\d")


def role_pattern(bureaus) -> re.Pattern:
    """役職の書き方。「渉外局長」のように局名が付くので、局の一覧から作る。"""
    names = "|".join(sorted({re.escape(b.removesuffix("局")) for b in bureaus}, key=len,
                            reverse=True))
    return re.compile(
        r"^(?:(?P<year>\d+)(?:st|nd|rd|th))?"
        rf"(?:(?:{names})局?)?"
        r"(?P<role>副?委員長|副?局長|部門長)$")


# 「学内募金部門長」のように、局名でない語が付いた役職。元・次期のものは現職とみなさない
_OTHER_LEAD = re.compile(r"^(?!元|前|旧|次)\D*?(?P<role>副?委員長|部門長)$")


def _lookup(table: dict, v, label: str, issues: Issues, default=None):
    """決まった語だけを読む。知らない語は、空欄と同じ扱いにして知らせる。"""
    s = clean(v).upper()
    if s and s not in table:
        issues.note(f"名簿の「{label}」に読めない値。空欄として扱う", clean(v))
    return table.get(s, default)


_TRISTATE = {"TRUE": True, "FALSE": False}
_GENDER = {"男性": Gender.male, "女性": Gender.female}
_TENT = {"指示できる": TentSkill.can_direct, "指示されればできる": TentSkill.can_if_directed,
         "できない": TentSkill.cannot}


def _norm_name(v: str) -> str:
    # 全角空白→半角、前後trim、連続空白を1つに
    return re.sub(r"\s+", " ", str(v).replace("\u3000", " ")).strip()


def _tokens(v) -> list[str]:
    if v is None or pd.isna(v):
        return []
    return [t.strip() for t in _SPLIT.split(str(v)) if t.strip()]


def _parse_role_token(token: str, roles_re: re.Pattern) -> tuple[int | None, str] | None:
    """役職トークンを (年度 or None, 役職名) に分解する。役職でなければ None。

    「渉外局長」のような局名+役職は、役職部分(局長)だけを取り出す。
    """
    m = roles_re.match(token)
    if not m:
        return None
    return (int(m["year"]) if m["year"] else None), m["role"]


def _parse_affiliations(dept, roles_re: re.Pattern) -> tuple[list[str], list[str]]:
    """部門列を (所属部門, 役職トークン) に分ける。

    役職は role で持つので、affiliations には含めない。
    """
    affiliations: list[str] = []
    role_tokens: list[str] = []
    for tok in _tokens(dept):
        (role_tokens if _parse_role_token(tok, roles_re) else affiliations).append(tok)
    return affiliations, role_tokens


def _parse_roles(remark, dept_role_tokens: list[str], roles_re: re.Pattern,
                 edition: int) -> dict:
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
        parsed = _parse_role_token(tok, roles_re)
        if parsed is None:
            if m := _OTHER_LEAD.match(tok):
                out["is_current_lead"] = True
                tok = m["role"]
            # 備考にある役職以外の語。年度付きは現職ロールに数えない
            if not _YEAR_PREFIX.match(tok) and tok not in out["role"]:
                out["role"].append(tok)
            continue
        year, role = parsed
        if year is not None and year < edition:
            out["is_alumni_lead"] = True
        elif year is not None and year > edition:
            out["is_next_lead"] = True
        else:  # 年度表記なし、または現年度 = 現職
            out["is_current_lead"] = True
            if role not in out["role"]:
                out["role"].append(role)
    return out


def fill_departments(people: list[Person], sheets: list, fmt: SourceFormat, issues: Issues) -> None:
    """名簿で部門が空欄か「未所属」の人を、シフト表の部門で補う。

    日によって書き方が違う人は、いちばん多くのシートにある書き方にする(一括置換で壊れたシートがあるため)。
    """
    if not fmt.columns["grid"].get("dept"):
        return
    said: dict[str, Counter] = {}
    for sheet in sheets:
        df = read_table(sheet, "grid", fmt, Issues())  # 問題は、その日のシフトの読み込みで報告する
        if df is None or "dept" not in df:
            continue
        for name, dept in zip(df["name"], df["dept"]):
            if clean(dept):
                said.setdefault(name_key(name), Counter())[clean(dept)] += 1
    roles_re = role_pattern({b for p in people for b in split_bureaus(p.bureau)})
    filled = Counter()
    for p in people:
        if clean(p.dept_raw) not in ("", "未所属") or not (found := said.get(name_key(p.name))):
            continue
        p.dept_raw = found.most_common(1)[0][0]
        # シフト表では「、」だけで区切る。「総務・財務・情報窓口部門」のような名前があるため
        p.affiliations = [d for x in re.split(r"[、,，]", p.dept_raw)
                          if (d := x.strip()) and not _parse_role_token(d, roles_re)]
        filled[p.bureau] += 1
    for bureau, n in filled.items():
        issues.note("名簿に部門がなく、シフト表の部門で補った人", f"{bureau} {n}人")


def _text(v) -> str | None:
    return (str(v).strip() or None) if pd.notna(v) else None


def normalize_persons(roster_csv: Path, fmt: SourceFormat, issues: Issues) -> list[Person]:
    df = read_table(roster_csv, "roster", fmt, issues)
    if df is None:
        return []
    for v in df["name"][df["bureau"].isna()]:
        issues.error(f"{roster_csv.name}: 局が空欄の人がいる: {clean(v)}")
    df = df[df["bureau"].notna()].reset_index(drop=True)
    for key, n in Counter(df["name"].map(name_key)).items():
        if n > 1:
            issues.error(f"{roster_csv.name}: 同じ名前が{n}行ある。希望を誰のものか決められない: {key}")
    roles_re = role_pattern({b for x in df["bureau"] for b in split_bureaus(str(x))})
    bureau = lambda v: split_bureaus(str(v))[:1 if fmt.multi_bureau == "first" else None]
    if several := [f"{'、'.join(b)}" for v in df["bureau"] if len(b := split_bureaus(str(v))) > 1]:
        issues.note("名簿の局が2つ以上ある人。" + ("最初の局の人とみなす" if fmt.multi_bureau == "first" else
                                       "どの局の業務にも入れるとみなす"), f"{len(several)}人")
    flag = lambda row, key: _lookup(_TRISTATE, row.get(key), fmt.columns["roster"][key][0], issues)

    people: list[Person] = []
    for i, row in df.iterrows():
        affiliations, dept_role_tokens = _parse_affiliations(row.get("dept"), roles_re)
        grade = _text(row.get("grade"))
        if grade and not _GRADE.match(grade):
            issues.note("名簿の「学年」が B1・M2 の形でない。院生かどうかを判定できない", grade)
        ext_group = _text(row.get("ext_group"))
        people.append(Person(
            person_id=f"P{i + 1:03d}",
            name=_norm_name(row["name"]),
            bureau=", ".join(bureau(row["bureau"])),
            affiliations=affiliations,
            dept_raw=_text(row.get("dept")),
            grade=grade,
            course=_text(row.get("course")),
            is_rookie=(flag(row, "rookie") is True),
            is_grad=(grade.startswith("M") if grade else False),
            health_check=flag(row, "health_check"),
            has_car=flag(row, "car"),
            license=flag(row, "license"),
            gender=_lookup(_GENDER, row.get("gender"), "性別", issues),
            tent_skill=_lookup(_TENT, row.get("tent"), "テント", issues, TentSkill.unknown),
            ext_groups=[ext_group] if ext_group else [],
            **_parse_roles(row.get("remark"), dept_role_tokens, roles_re, fmt.edition),
        ))
    return people
