"""元データの書式と、表の読み込み。

年によって列名やファイル名が変わりうる。変わったときに、黙って読み飛ばしたり
空欄扱いにしたりせず、何が違うかを Issues に集めて一度に知らせる。
"""

from __future__ import annotations

import csv
import difflib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

import pandas as pd
import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from .slots import TIME_TO_INDEX

FORMAT_FILE = "format.yaml"
HEADER_SEARCH_ROWS = 10
# ないと正しく解けない列。ほかの列は、なければ警告だけ出して空欄として扱う
REQUIRED = {
    "roster": {"name", "bureau"},
    "tasks": {"name", "day", "start", "end", "owner", "level", "min_staff"},
    "grid": {"name"},
}
KIND = {"roster": "名簿", "tasks": "全タスク", "grid": "希望・シフト"}


# 1つだけのときは、一覧にせず「name: 業務名」と書いてもよい
StrList = Annotated[list[str], BeforeValidator(lambda v: [v] if isinstance(v, str) else v)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Files(_Strict):
    workbook: StrList
    roster: StrList
    tasks: StrList
    wishes: StrList
    shift: dict[str, StrList]


class Sheets(_Strict):
    roster: StrList
    tasks: StrList
    shift: dict[str, StrList]


class WishMarks(_Strict):
    note: StrList
    fill: str = Field(pattern=r"^(#[0-9a-fA-F]{6})?$")

    def __bool__(self) -> bool:
        return bool(self.note or self.fill)


class Words(_Strict):
    break_: StrList = Field(alias="break")
    standby: StrList
    absent: StrList
    absent_on_day: StrList
    absent_all_day: StrList
    present: StrList
    late: StrList
    meal: StrList

    def _mentions_present(self, s: str) -> bool:
        return any(s == w or (len(w) > 1 and w in s) for w in map(clean, self.present))

    def says_present(self, cell: str) -> bool:
        """1文字の語(○ など)は完全一致、それ以外は部分一致で見る。"""
        s = clean(cell)
        return s not in self.absent and self._mentions_present(s) and not self.is_mixed(cell)

    def is_mixed(self, cell: str) -> bool:
        """「就寝のため参加不可」のように、出勤できる語と、できない語か遅刻の語が両方あるか。"""
        s = clean(cell)
        return s not in map(clean, [*self.absent, *self.present]) and self._mentions_present(s) and any(
            w in s for w in map(clean, [*self.absent, *self.late]))


class StaffWords(_Strict):
    maximum: StrList
    effort: StrList
    everyone: StrList


class SourceFormat(_Strict):
    edition: int
    files: Files
    sheets: Sheets
    wishes_in_shift: WishMarks
    days: StrList
    weathers: StrList
    cross_bureaus: StrList
    multi_bureau: Literal["all", "first"]
    columns: dict[str, dict[str, StrList]]
    words: Words
    staff_words: StaffWords
    meal_slots: int = Field(gt=0)

    @property
    def source(self) -> str:
        n = self.edition
        suffix = "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{n}{suffix}"


@dataclass
class Sheet:
    """CSV 以外から読んだ表。CSV の Path の代わりに渡す。"""
    name: str
    rows: list[list[str | None]]
    marked: bool = False  # 「参加不可」などの印から作った希望。書かれた理由の意味は疑わなくてよい


class UnreadableFile(ValueError):
    pass


class SourceError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("元データを読めない:\n" + "\n".join(f"- {e}" for e in errors))


class Issues:
    """読み込み中に見つけた問題。errors があれば最後にまとめて止める。"""

    def __init__(self) -> None:
        self.errors: list[str] = []
        self._notes: dict[str, list[str]] = defaultdict(list)

    def error(self, text: str) -> None:
        if text not in self.errors:
            self.errors.append(text)

    def note(self, category: str, item: str = "") -> None:
        """同じ種類の警告は1行にまとめる。"""
        self._notes[category].append(item)

    @property
    def warnings(self) -> list[str]:
        out = []
        for category, items in self._notes.items():
            shown = list(dict.fromkeys(x for x in items if x))
            more = f"、ほか{len(shown) - 8}件" if len(shown) > 8 else ""
            out.append(category + (f"({len(items)}件): " + "、".join(shown[:8]) + more
                                   if shown else ""))
        return out

    def stop_if_errors(self) -> None:
        if self.errors:
            raise SourceError(self.errors)


def _merge(base: dict, extra: Mapping) -> dict:
    out = dict(base)
    for k, v in extra.items():
        out[k] = _merge(out[k], v) if isinstance(v, Mapping) and isinstance(out.get(k), dict) else v
    return out


def load_format(data_dir: str | Path | None = None, path: str | Path | None = None,
                edition: int | None = None) -> SourceFormat:
    """既定の書式に、回ごとの formats/<回>.yaml、データの場所の format.yaml(または path)を順に重ねる。"""
    data = yaml.safe_load(
        files("seeft_normalize").joinpath("source_format.yaml").read_text(encoding="utf-8"))
    known = {kind: set(keys) for kind, keys in data["columns"].items()}
    if path is None and data_dir is not None and (Path(data_dir) / FORMAT_FILE).exists():
        path = Path(data_dir) / FORMAT_FILE
    own = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {} if path is not None else {}
    bundled = files("seeft_normalize").joinpath(
        f"formats/{edition or own.get('edition', data['edition'])}.yaml")
    if bundled.is_file():
        data = _merge(data, yaml.safe_load(bundled.read_text(encoding="utf-8")))
    data = _merge(data, own)
    if edition is not None:
        data["edition"] = edition
    try:
        fmt = SourceFormat.model_validate(data)
    except ValidationError as e:
        raise SourceError([f"{path or FORMAT_FILE} の {'.'.join(map(str, x['loc']))}: {x['msg']}"
                           for x in e.errors()]) from None
    # 項目名の書き間違いは、放っておくと既定の列名のまま読まれてしまう
    if typos := [f"{path} の columns.{kind}.{key}: 知らない項目。使えるのは "
                 + "・".join(sorted(known.get(kind, known)))
                 for kind, keys in fmt.columns.items() for key in keys
                 if key not in known.get(kind, {})]:
        raise SourceError(typos)
    return fmt


def clean(v) -> str:
    """全角・半角と空白の揺れを吸収した文字列。空欄は空文字。"""
    if v is None or pd.isna(v):
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(v))).strip()


def _squash(v) -> str:
    """列名の照合用。改行や空白も取り除く。"""
    return clean(v).replace(" ", "")


def name_key(v) -> str:
    """人名の照合用。姓と名の間の空白の有無は区別しない。"""
    return _squash(v)


def pad_time(v) -> str | None:
    """「6:00」「06:00」「6:00:00」「6:00(全角)」を HH:MM にする。時刻でなければ None。"""
    m = re.fullmatch(r"(\d{1,2}):([0-5]\d)(?::00)?", clean(v))
    return f"{int(m[1]):02d}:{m[2]}" if m else None


def find_files(data_dir: str | Path, patterns: list[str], edition: int) -> list[Path]:
    # macOS は濁点を分けた形(NFD)でファイル名を返すことがあるので、NFC に揃えて比べる
    nfc = lambda s: unicodedata.normalize("NFC", s)
    wanted = [nfc(p.replace("{edition}", str(edition))) for p in patterns]
    return sorted(f for f in Path(data_dir).iterdir()
                  if any(fnmatchcase(nfc(f.name), p) for p in wanted))


def find_one(data_dir: str | Path, patterns: list[str], label: str, fmt: SourceFormat,
             issues: Issues, required: bool = True) -> Path | None:
    found = find_files(data_dir, patterns, fmt.edition)
    if len(found) == 1:
        return found[0]
    names = [p.replace("{edition}", str(fmt.edition)) for p in patterns]
    if found:
        issues.error(f"{label}のファイルが{len(found)}つあり、どれを使うか決められない: "
                     + "、".join(f.name for f in found))
    elif required:
        issues.error(f"{label}のファイルがない({data_dir})。探した名前: " + "、".join(names)
                     + "。回が違うなら edition、名前が違うなら files を format.yaml に書く")
    return None


def _frame(rows: list[list]) -> pd.DataFrame:
    # 注意書きの行など、列数の足りない行は空欄で埋める
    width = max(map(len, rows), default=0)
    return pd.DataFrame([[c if c and c.strip() else None for c in r] + [None] * (width - len(r))
                         for r in rows], dtype=object)


def _read_raw(path: Path | Sheet) -> pd.DataFrame:
    if isinstance(path, Sheet):
        return _frame(path.rows)
    for encoding in ("utf-8-sig", "cp932"):
        try:
            with open(path, encoding=encoding, newline="") as f:
                rows = list(csv.reader(f))
            break
        except UnicodeDecodeError:
            continue
    else:
        raise UnreadableFile(f"{path.name}: 文字コードが UTF-8 でも Shift_JIS でもない")
    return _frame(rows)


def read_table(path: Path | Sheet, kind: str, fmt: SourceFormat,
               issues: Issues) -> pd.DataFrame | None:
    """見出しの行を探して読み、列名を項目名(name, bureau など)に直す。

    時刻の列は HH:MM にする。必要な列がなければ issues に書いて None を返す。
    """
    aliases = {_squash(a): key for key, names in fmt.columns[kind].items() for a in names}
    try:
        raw = _read_raw(path)
    except UnreadableFile as e:
        issues.error(str(e))
        return None
    head = raw.head(HEADER_SEARCH_ROWS)
    hits = [len({aliases[c] for c in map(_squash, row) if c in aliases})
            + (sum(pad_time(c) is not None for c in row) if kind == "grid" else 0)
            for row in head.itertuples(index=False)]
    at = max(range(len(hits)), key=hits.__getitem__) if hits else 0
    header = [clean(c) for c in raw.iloc[at]] if hits else []

    names, seen, duplicated = [], {}, False
    for i, c in enumerate(header):
        key = aliases.get(_squash(c)) or (pad_time(c) if kind == "grid" else None)
        if key in seen:
            duplicated = True
            issues.error(f"{path.name}: 「{c}」と「{seen[key]}」が同じ項目の列になっている")
        if key:
            seen[key] = c
        names.append(key or f"_{i}")
    unknown = [c for c, n in zip(header, names) if n.startswith("_") and c]

    # 候補の列名がない項目は、その年にはない列
    lost = [k for k, names in fmt.columns[kind].items() if names and k not in seen]
    for key in lost:
        label = "・".join(fmt.columns[kind][key])
        # 候補の列名と文字が似ている列を挙げる
        near = [c for c in unknown
                if any(difflib.SequenceMatcher(None, c, a).ratio() >= 0.4
                       for a in fmt.columns[kind][key])]
        hint = f"。「{'」「'.join(near[:3])}」のことかもしれない" if near else ""
        if key in REQUIRED[kind]:
            others = f"。使われていない列: {'、'.join(unknown[:12])}" if unknown and not near else ""
            issues.error(f"{path.name}: {KIND[kind]}に「{label}」の列がない{hint}{others}。"
                         f"列名が変わったなら format.yaml の columns.{kind}.{key} に書く")
        else:
            issues.note(f"{KIND[kind]}に列がない。空欄として扱う", f"「{label}」{hint}")
    if kind != "grid" and unknown:
        issues.note(f"{KIND[kind]}の読んでいない列。人の割り当てに関わるものがないか確認する",
                    "、".join(unknown))
    if duplicated or REQUIRED[kind] & set(lost):
        return None
    df = raw.iloc[at + 1:].copy()
    df.columns = names
    if kind == "grid" and not _check_times(path, [n for n in names if pad_time(n)], issues):
        return None
    return df[df["name"].notna()].reset_index(drop=True)


def _check_times(path: Path, times: list[str], issues: Issues) -> bool:
    """時刻の列が15分刻みで続いているか。抜けたコマを出勤可と誤解しないため。"""
    index = sorted(TIME_TO_INDEX[t] for t in times if t in TIME_TO_INDEX)
    if outside := [t for t in times if t not in TIME_TO_INDEX]:
        issues.note("6:00〜23:45・15分刻みに当てはまらない時刻の列。読まない",
                    f"{path.name}: {'・'.join(outside[:6])}")
    if not index:
        issues.error(f"{path.name}: 時刻の列(6:00 など)が見つからない")
        return False
    if gaps := sorted(set(range(index[0], index[-1])) - set(index)):
        times_of = {i: t for t, i in TIME_TO_INDEX.items()}
        issues.error(f"{path.name}: 時刻の列が15分刻みで続いていない。"
                     f"{times_of[gaps[0]]} など{len(gaps)}列がない")
        return False
    return True


def time_columns(df: pd.DataFrame) -> dict[str, int]:
    """時刻の列 → コマ番号(0–71)。"""
    return {c: TIME_TO_INDEX[c] for c in df.columns if c in TIME_TO_INDEX}


def match_names(df: pd.DataFrame, people, path: Path, issues: Issues) -> list[str | None]:
    """各行の person_id。名簿にない名前は None にして知らせる。"""
    by_name = {name_key(p.name): p.person_id for p in people}
    pids = [by_name.get(name_key(v)) for v in df["name"]]
    if people:
        lost = [v for v, pid in zip(df["name"], pids) if pid is None]
        if len(df) and len(lost) == len(df):
            issues.error(f"{path.name}: 名前が1人も名簿と一致しない。例: "
                         + "、".join(clean(v) for v in lost[:3]))
        for v in lost if len(lost) < len(df) else []:
            issues.note("名簿にない名前。この行は読まない", f"{clean(v)}({path.name})")
    return pids
