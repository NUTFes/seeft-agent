"""記入欄付きの質問票(.xlsx)を書き出し、記入済みのものを読む。

1局1シート、1業務1行。同じ業務への指摘は1行にまとめる。
直し方の候補(何名まで減らせば解消するか)は載せない。答えがその数字に引っ張られ、
「本当に必要な人数」が分からなくなるため。候補は診断の Markdown のほうにある。
人が足りない時間は、シートの上に1回だけ書く。業務の行ごとに「28名足りない」と書くと、
その業務だけで28名足りないように読めるため。
質問が多いと答えてもらえないので、局ごとに、答えで変わる人数 × 時間が大きいものだけに絞れる(top)。
省いた質問は、答えを反映して作り直した次の質問票に出てくる。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from unicodedata import east_asian_width

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

from seeft_eval.member_rules import who_text, who_words
from seeft_normalize.schema import IntermediateSchema, Task, belongs
from seeft_normalize.source import clean, pad_time
from seeft_rules.members import count_text, read_count, read_who, vocabulary

from .capacity import ALL, Capacity
from .diagnose import KINDS, Finding
from .fixes import Fix, cross_bureaus, last_answers

ALL_TAB = "全体(執行部)"
KEEP, CHANGE, DROP = "今のままでよい", "変える", "この業務はやらない"
LEVELS = {1: "誰でもよい", 2: "担当局1人+他局", 3: "担当局の人だけ"}
ANSWER, MEMO, KEY = "回答", "メモ(理由など)", "整理番号(消さない)"
FIELDS = {"min_staff": "最低人数", "opt_staff": "適性人数", "max_staff": "最大人数",
          "start_time": "開始", "end_time": "終了", "level": "入れる人", "owner_bureau": "管轄",
          "meal_slots": "食事の長さ"}
STAFF = ("min_staff", "opt_staff", "max_staff")
WHO, COUNT = "どんな人", "何人"  # 暗黙の決まりの質問があるシートだけに付ける列
HEADER = ["業務", "確認したいこと", "今の値", ANSWER, *FIELDS.values(), WHO, COUNT, MEMO, KEY]
WIDTHS = [26, 52, 24, 18, 9, 9, 9, 8, 8, 17, 11, 11, 20, 14, 30, 11]
MEAL_COLUMN = FIELDS["meal_slots"]  # 食事の質問があるシートだけに付ける列
OPTIONAL = {MEAL_COLUMN: "meal_slots", WHO: "who", COUNT: "count"}  # 列 → それを使う質問の項目
COUNT_CHOICES = ["だけ", "1人以上", "2人以上", "3人以上", "できれば1人以上"]
MEAL_CHOICES = [15, 30, 45, 60, 90, 120]  # 選択肢(分)
# 答えが人数に直接は響かない質問(人選、仮の人数の確認)の重み。人数を変える質問を先に聞く
INDIRECT = 0.5
NO_TASK = "-"   # 業務に結び付かない質問の整理番号。答えはメモに書いてもらう

_FONT = "Yu Gothic"  # Excel の Windows・Mac 両方にある日本語フォント
_ASK = PatternFill("solid", fgColor="FFF2CC")      # 特に答えてほしい欄
_HEAD = PatternFill("solid", fgColor="D9E2F3")
_LINE = Border(*[Side(style="thin", color="BFBFBF")] * 4)


@dataclass
class Row:
    title: str
    task: Task | None = None
    texts: list[str] = field(default_factory=list)
    previous: str = ""                                   # 前回の回答
    shortages: list[int] = field(default_factory=list)   # 関わる不足の番号
    fields: set[str] = field(default_factory=set)
    can_ask_others: bool = False  # 他局に頼めば解消しうる
    who: str = ""  # 「どんな人」の欄に先に書いておく候補
    weight: float = 0  # 答えで変わりうる大きさ(人 × コマ)。絞るときに使う

    @property
    def text(self) -> str:
        """不足がいくつあっても、質問は1回だけ書く。"""
        lines = [self.previous] if self.previous else []
        if self.shortages:
            lines += [f"【{KINDS['contradiction']}】上の{'・'.join(f'不足{n}' for n in self.shortages)}"
                      f"の時間に、この業務で{self.task.min_staff}名使っている。",
                      "→ 人数を減らす、時間をずらす" + ("、他局に頼む" if self.can_ask_others else "")
                      + "ことはできますか？"]
        return "\n".join(lines + self.texts)


@dataclass
class Tab:
    rows: list[Row]
    shortages: list[str]  # シートの上に書く不足の説明。Row.shortages の番号は1から
    left_out: int = 0     # 絞ったために載せていない質問の数


def _tab_of(t: Task, bureaus: set[str]) -> str:
    return t.owner_bureau if t.owner_bureau in bureaus and not t.is_cross_bureau else ALL_TAB


def _weight(f: Finding, t: Task, cap: Capacity) -> float:
    """矛盾のほかの質問の大きさ(人 × コマ)。"""
    if f.kind == "past_gap":
        return f.size
    staff = t.min_staff or t.opt_staff or (t.past_staff.seen if t.past_staff else 0) or 1
    work = staff * (len(cap.active.get(t.task_id, ())) or 4)  # 時刻が空欄なら1時間とみなす
    unknown = f.kind == "missing" and (not cap.active.get(t.task_id) or (t.min_staff is None and t.opt_staff is None))
    return work * (1 if f.kind == "people" or unknown else INDIRECT)


def build_rows(schema: IntermediateSchema, findings: list[Finding], top: int | None = None) -> dict[str, Tab]:
    """シート名(局) → 質問。行は findings の順(矛盾が先)に並べる。top があれば、局ごとに大きいものだけを残す。"""
    cap = Capacity.of(schema)
    tasks = {t.task_id: t for t in schema.tasks}  # cap.tasks には食事が入っていない
    index = {sid: i for i, sid in enumerate(cap.slots)}
    bureaus = schema.bureaus
    answers = last_answers(schema)
    tabs: dict[str, dict[str, Row]] = defaultdict(dict)
    shortages: dict[str, list[str]] = defaultdict(list)

    def number(tab: str, f: Finding) -> int:
        """そのシートでの不足の番号。初めて出てきたら上の説明に加える。"""
        if f.shortage not in shortages[tab]:
            shortages[tab].append(f.shortage)
        return shortages[tab].index(f.shortage) + 1

    def add(t: Task, text: str | None, fields) -> Row:
        row = tabs[_tab_of(t, bureaus)].setdefault(t.task_id, Row(t.name, t))
        if t.task_id in answers:
            row.previous = "前回の回答: " + _describe(answers[t.task_id])
        if text:
            row.texts.append(text)
        row.fields |= set(fields)
        return row

    def add_open(tab: str, title: str, text: str) -> None:
        # 業務に結び付かない質問は、局全体に関わるので必ず残す
        tabs[tab][f"{title}{text}"] = Row(title, texts=[text], weight=float("inf"))

    for f in findings:
        tag = f"【{KINDS[f.kind]}】"
        if f.kind == "contradiction":
            lack = cap.lack(f.ask)
            here = [index[s] for s in f.slots]
            effect = {}  # 1名まで減らしたときに埋まる不足(人 × コマ)
            for tid in f.task_ids:
                spare = cap.demand(f.ask, cap.tasks[tid]) - 1
                effect[tid] = sum(min(spare, lack[i]) for i in here if i in cap.active[tid])
            for tid in sorted((t for t in effect if effect[t]), key=lambda t: -effect[t]):
                t = cap.tasks[tid]
                row = add(t, None, ["min_staff"])
                row.weight += effect[tid]
                row.shortages.append(number(_tab_of(t, bureaus), f))
                row.can_ask_others |= f.ask != ALL and t.level == 3
            if not any(effect.values()):
                tab = ALL_TAB if f.ask == ALL else f.ask
                add_open(tab, f.title,
                         f"{tag}上の不足{number(tab, f)}は、1名ずつの業務だけで人が足りない。やめる・まとめる・ずらせる業務はありますか？"
                         + "　対象: " + "、".join(cap.tasks[t].name for t in f.task_ids))
        elif f.task_ids and f.kind != "tight":
            for tid in f.task_ids:
                # 質問票では「レベル」を「入れる人」の欄で答えてもらう
                facts = [x.replace("レベルが", "入れる人(レベル)が") for x in f.facts]
                row = add(tasks[tid], tag + "。".join(facts) + "。" + f.question, f.fields)
                row.weight += _weight(f, tasks[tid], cap)
                row.who = row.who or "、".join(who_words(f.who))
        elif f.kind == "tight":
            add_open(ALL_TAB if f.ask == ALL else f.ask, f.title,
                     tag + "。".join(f.facts) + "。" + f.question)
    known = {a.person_id for a in schema.availability}
    for bureau in sorted(bureaus):
        if lost := [p.name for p in schema.people
                    if belongs(p.bureau, bureau) and p.person_id not in known]:
            add_open(bureau, f"希望データがない人が{len(lost)}名いる",
                     f"【{KINDS['missing']}】{'、'.join(lost)}。このままだと、全時間帯で出勤できるとみなす。"
                     "希望を再提出してもらえますか？")

    def pick(rows: list[Row]) -> list[Row]:
        kept = sorted(range(len(rows)), key=lambda i: (-rows[i].weight, i))[:top]
        return [rows[i] for i in sorted(kept)]

    return {tab: Tab(kept := pick(list(tabs[tab].values())), shortages[tab], len(tabs[tab]) - len(kept))
            for tab in sorted(tabs, key=lambda x: (x != ALL_TAB, x))}


def _minutes(n: int) -> str:
    return (f"{n // 60}時間" if n >= 60 else "") + (f"{n % 60}分" if n % 60 or not n else "")


def _show(key: str, value) -> str:
    if value is None:
        return "空欄"
    if key in STAFF:
        return f"{value}名"
    if key == "meal_slots":
        return _minutes(value * 15)
    return LEVELS.get(value, str(value)) if key == "level" else str(value)


def _describe(to: dict) -> str:
    if not to:
        return KEEP
    if to.get("max_staff") == 0:
        return DROP
    member = [f"{who_text(m['who'])}: {'できれば' if m['soft'] else ''}{count_text(m['bound'], m.get('n'))}"
              for k, m in to.items() if k == "member"]
    return "、".join([f"{FIELDS[k]}を{_show(k, v)}に変更" for k, v in to.items() if k != "member"] + member)


def _now(t: Task, schema: IntermediateSchema) -> str:
    when = f"{t.start_time or '空欄'}〜{t.end_time or '空欄'}"
    if schema.is_meal(t):  # 人数と入れる人の欄は使わない
        return "\n".join([when, f"1人{_show('meal_slots', schema.meal_slots(t))}",
                          f"管轄: {_show('owner_bureau', t.owner_bureau)}"])
    staff = " ".join(f"{name}{'空欄' if n is None else n}"
                     for name, n in [("最低", t.min_staff), ("適性", t.opt_staff), ("最大", t.max_staff)])
    return "\n".join([
        when,
        f"人数: {t.staff_word}" if t.staff_word else staff + ("(仮)" if t.staff_from_past else ""),
        f"入れる人: {_show('level', t.level)}", f"管轄: {_show('owner_bureau', t.owner_bureau)}"])


def write_sheet(path: str | Path, schema: IntermediateSchema,
                findings: list[Finding], top: int | None = None) -> dict[str, Tab]:
    """質問票を書き、シートごとの質問を返す。"""
    tabs = build_rows(schema, findings, top)
    owners = sorted(schema.bureaus) + sorted(cross_bureaus(schema))
    scope = schema.meta.get("scope", {})
    label = " ".join(x for x in (schema.meta.get("source"), scope.get("day"),
                                 scope.get("weather")) if x)
    wb = Workbook()
    wb.remove(wb.active)
    for name, tab in tabs.items():
        _write_tab(wb.create_sheet(re.sub(r"[\\/*?:\[\]]", "_", name)[:31]), name, tab, schema, label, owners)
    if not tabs:
        wb.create_sheet("質問なし")["A1"] = "確認が必要な点は見つからなかった"
    wb.save(path)
    return tabs


def _lines(text: str, width: int) -> int:
    """折り返した後の行数。全角は半角2文字分として数える。"""
    size = lambda s: sum(2 if east_asian_width(c) in "WFA" else 1 for c in s)
    return sum(max(1, -(-size(x) // (width - 2))) for x in text.split("\n"))


def _write_tab(ws, name: str, tab: Tab, schema: IntermediateSchema, label: str,
               owners: list[str]) -> None:
    rows = tab.rows
    columns = [(h, w) for h, w in zip(HEADER, WIDTHS)
               if h not in OPTIONAL or any(OPTIONAL[h] in r.fields for r in rows)]
    header = [h for h, _ in columns]
    ws["A1"] = f"{name} ルールの確認票" + (f"({label})" if label else "")
    ws["A1"].font = Font(name=_FONT, bold=True, size=14)
    notes = [
        f"1. 「{ANSWER}」を選ぶ。「{CHANGE}」のときは、変えるところだけ右の欄に書く。"
        "黄色は特に答えてほしい欄。空欄のところは今の値のまま。",
        "2. 人数は、今の数字に合わせず、実際に必要だと思う人数を書く。分からないときは空欄のまま、メモに書く。",
    ]
    if WHO in header:
        notes.append(f"3. 【{KINDS['habit']}】は、過去のシフトの偏りから見つけた候補で、決まりとは限らない。"
                     f"決まりなら「{COUNT}」を選ぶ(「{WHO}」が違えば直す)。たまたまなら「{KEEP}」を選ぶ。")
    if tab.left_out:
        notes.append(f"{len(notes) + 1}. 影響の大きい{len(rows)}問に絞っている。残りの{tab.left_out}問は、必要なら次の質問票で聞く。")
    if tab.shortages:
        notes += [f"{len(notes) + 1}. 矛盾の質問は、減らせたときの効果が大きい順に並んでいる。", "",
                  "人が足りない時間(同じ時間の業務を全部合わせた不足。1つの業務での不足ではない)",
                  *(f"不足{n}: {x}" for n, x in enumerate(tab.shortages, start=1))]
    for i, text in enumerate(notes, start=2):
        ws.cell(i, 1, text or None).font = Font(name=_FONT, size=10, bold=text.startswith(("人が", "不足")))
    top = len(notes) + 3
    for c, (name, width) in enumerate(columns, start=1):
        cell = ws.cell(top, c, name)
        cell.font, cell.fill, cell.border = Font(name=_FONT, bold=True, size=10), _HEAD, _LINE
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[cell.column_letter].width = width
    # 説明が長いときに上の行まで固定すると、画面が埋まって下へ動かせなくなる
    ws.freeze_panes = ws.cell(top + 1 if top <= 12 else 1, 2)

    asked = {name: key for key, name in FIELDS.items()}
    for r, row in enumerate(rows, start=top + 1):
        text = row.text
        values = {"業務": row.title, "確認したいこと": text, "今の値": _now(row.task, schema) if row.task else "",
                  WHO: row.who or None, KEY: row.task.task_id if row.task else NO_TASK}
        for c, name in enumerate(header, start=1):
            cell = ws.cell(r, c, values.get(name))
            if name in values:
                cell.data_type = "s"  # 「=」で始まる名前を数式にしない
            cell.font, cell.border = Font(name=_FONT, size=10), _LINE
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if name in (FIELDS["start_time"], FIELDS["end_time"], MEAL_COLUMN):
                cell.number_format = "@"  # 9:00 を時刻の数値に変えさせない
            wanted = (asked.get(name) in row.fields or name == (ANSWER if row.task else MEMO)
                      or (name == COUNT and "count" in row.fields))
            if wanted:
                cell.fill = _ASK
        ws.row_dimensions[r].height = 14 * max(
            _lines(str(values.get(name) or ""), width) for name, width in columns) + 4

    if rows:
        for name, choices in [(ANSWER, [KEEP, CHANGE, DROP]), (FIELDS["level"], LEVELS.values()),
                              (FIELDS["owner_bureau"], owners),
                              (MEAL_COLUMN, map(_minutes, MEAL_CHOICES)), (COUNT, COUNT_CHOICES)]:
            if name not in header:
                continue
            dv = DataValidation(type="list", formula1=f'"{",".join(choices)}"', allow_blank=True)
            ws.add_data_validation(dv)
            letter = ws.cell(top, header.index(name) + 1).column_letter
            dv.add(f"{letter}{top + 1}:{letter}{top + len(rows)}")
    ws.page_setup.orientation, ws.page_setup.fitToHeight = "landscape", 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


# ---- 読み込み ----

class AnswerError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("質問票を読めない:\n" + "\n".join(f"- {e}" for e in errors))


@dataclass
class Answers:
    fixes: list[Fix]
    unanswered: Counter        # シート名 → 答えのない業務の数
    adjusted: list[str]        # 書かれていない人数を、書かれた人数に合わせて動かしたもの
    notes: list[str]           # 人が読んで判断する必要があるメモ

    def summary(self) -> str:
        kept = sum(f.keep for f in self.fixes)
        lines = [f"回答 {len(self.fixes)}件(変更 {len(self.fixes) - kept}件、今のまま {kept}件)"
                 f" / 未回答 {self.unanswered.total()}件"]
        if self.unanswered:
            lines.append("  未回答: " + "、".join(f"{k} {n}件" for k, n in self.unanswered.items()))
        lines += [f"  人数を合わせた: {x}" for x in self.adjusted]
        lines += [f"  メモ: {x}" for x in self.notes]
        return "\n".join(lines)


def _read_time(v) -> str | None:
    if isinstance(v, datetime) or isinstance(v, time):
        return v.strftime("%H:%M")
    if isinstance(v, timedelta):  # 24:00 など
        minutes = round(v.total_seconds() / 60)
        return f"{minutes // 60:02d}:{minutes % 60:02d}"
    s = pad_time(v)
    return s if s and s <= "24:00" else None


def _read_count(v) -> int | None:
    m = re.fullmatch(r"(\d+)(?:\.0)?\s*[人名]?", clean(v))
    return int(m[1]) if m else None


def _read_length(v) -> int | None:
    """「30分」「1時間」「1時間半」「1:30」「60」をコマ数にする。15分単位でなければ読めない扱い。"""
    if isinstance(v, (time, datetime)):
        minutes = v.hour * 60 + v.minute
    elif isinstance(v, timedelta):
        minutes = round(v.total_seconds() / 60)
    else:
        s = clean(v).replace(" ", "")
        if m := re.fullmatch(r"(\d+):(\d\d)", s):
            minutes = int(m[1]) * 60 + int(m[2])
        elif m := re.fullmatch(r"(\d+(?:\.\d+)?)時間(?:(半)|(\d+)分)?", s):
            minutes = float(m[1]) * 60 + (30 if m[2] else int(m[3] or 0))
        elif m := re.fullmatch(r"(\d+)(?:\.0)?分?", s):
            minutes = int(m[1])
        else:
            return None
    return int(minutes // 15) if minutes > 0 and minutes % 15 == 0 else None


def _read_level(v) -> int | None:
    s = clean(v).replace(" ", "")
    by_label = {clean(name).replace(" ", ""): n for n, name in LEVELS.items()}
    m = re.fullmatch(r"(?:レベル)?([123])(?:\.0)?", s)
    return by_label.get(s) or (int(m[1]) if m else None)


def _align_staff(t: Task, given: dict) -> tuple[dict, list[str]]:
    """最低・適性・最大のうち、書かれなかったものを、書かれたものに合わせて動かす。"""
    low, opt, high = (given.get(k, getattr(t, k)) for k in STAFF)
    if "min_staff" in given:
        opt = max(opt, low) if opt is not None and "opt_staff" not in given else opt
        high = max(high, low) if high is not None and "max_staff" not in given else high
    if "opt_staff" in given:
        low = min(low, opt) if low is not None and "min_staff" not in given else low
        high = max(high, opt) if high is not None and "max_staff" not in given else high
    if "max_staff" in given:
        low = min(low, high) if low is not None and "min_staff" not in given else low
        opt = min(opt, high) if opt is not None and "opt_staff" not in given else opt
    moved = {k: v for k, v in zip(STAFF, (low, opt, high))
             if k not in given and v != getattr(t, k)}
    return {**given, **moved}, [f"{t.name}の{FIELDS[k]} {getattr(t, k)}名 → {v}名"
                                for k, v in moved.items()]


def _read_member(cells: dict, words: dict[str, list[str]]) -> tuple[dict | None, list[str]]:
    """「どんな人」「何人」の欄。「どんな人」は候補が先に書いてあるので、「何人」が空欄なら答えていないとみなす。"""
    if not (text := clean(cells.get(COUNT))):
        return None, []
    count = read_count(text.removeprefix("できれば"))
    errors = [] if count else [f"「{COUNT}」が読めない: {text}"]
    who = []
    for w in filter(None, map(str.strip, re.split(r"[、,・/]", clean(cells.get(WHO))))):
        if found := read_who(w, words):
            who += found
        else:
            errors.append(f"「{WHO}」に書けない語、または名簿に1人もいない部門: {w}")
    if not who and not errors:
        errors.append(f"「{COUNT}」があるのに、「{WHO}」が空欄")
    if errors:
        return None, errors
    return dict(who=list(dict.fromkeys(who)), bound=count[0], n=count[1], soft=text.startswith("できれば")), []


def _read_row(cells: dict, t: Task, owners: set[str], is_meal: bool,
              words: dict[str, list[str]]) -> tuple[dict | None, list[str], list[str]]:
    """1行の回答。(変更, 合わせた人数, 誤り) を返す。未回答なら変更は None。"""
    parsers = {**dict.fromkeys(STAFF, _read_count), "start_time": _read_time,
               "end_time": _read_time, "level": _read_level, "meal_slots": _read_length,
               "owner_bureau": lambda v: clean(v) if clean(v) in owners else None}
    given, errors = {}, []
    for key, parse in parsers.items():
        raw = cells.get(FIELDS[key])
        if not clean(raw):
            continue
        given[key] = parse(raw)
        if given[key] is None:
            errors.append(f"「{FIELDS[key]}」が読めない: {clean(raw)}")
    member, wrong = _read_member(cells, words)
    errors += wrong
    if member and is_meal:
        errors.append(f"食事なのに、「{COUNT}」が書かれている")
    if "meal_slots" in given and not is_meal:
        errors.append(f"食事ではない業務なのに、「{MEAL_COLUMN}」が書かれている")
    answer = clean(cells.get(ANSWER))
    if answer and answer not in (KEEP, CHANGE, DROP):
        errors.append(f"「{ANSWER}」が選択肢にない: {answer}")
    if errors:
        return None, [], errors
    if answer in (KEEP, DROP):
        if given or member:
            return None, [], [f"「{answer}」なのに、右の欄にも書かれている"]
        return ({} if answer == KEEP else dict.fromkeys(STAFF, 0)), [], []
    if not given and not member:
        return None, [], ["「変える」なのに、変える値が書かれていない"] if answer else []
    changes, moved = _align_staff(t, given)
    staff = [x for k in STAFF if (x := changes.get(k, getattr(t, k))) is not None]
    if staff != sorted(staff):
        errors.append(f"最低・適性・最大の大小が逆: {'・'.join(map(str, staff))}")
    start, end = (changes.get(k, getattr(t, k)) for k in ("start_time", "end_time"))
    if {"start_time", "end_time"} & given.keys() and start and end and start >= end:
        errors.append(f"終了({end})が開始({start})以前")
    return changes | ({"member": member} if member else {}), moved, errors


def read_answers(paths, schema: IntermediateSchema) -> Answers:
    """記入済みの質問票を読む。誤りは全部集めてから AnswerError で知らせる。"""
    tasks = {t.task_id: t for t in schema.tasks}
    owners, words = schema.bureaus | cross_bureaus(schema), vocabulary(schema)
    fixes: dict[str, Fix] = {}
    asked: dict[str, str] = {}
    adjusted, notes, errors = [], [], []

    for path in map(Path, paths):
        try:
            wb = load_workbook(path, data_only=True)
        except Exception as e:  # openpyxl は壊れ方によって違う例外を出す
            errors.append(f"{path.name}: Excel ファイル(.xlsx)として開けない({type(e).__name__})")
            continue
        found = False
        for ws in wb:
            table = [list(r) for r in ws.iter_rows(values_only=True)]
            top = next((i for i, r in enumerate(table) if {ANSWER, KEY} <= {clean(c) for c in r}), None)
            if top is None:
                continue
            found = True
            header = [clean(c) for c in table[top]]
            if lost := [h for h in HEADER if clean(h) not in header and h not in OPTIONAL]:
                errors.append(f"{path.name}「{ws.title}」: 列がない: {'、'.join(lost)}")
                continue
            for n, values in enumerate(table[top + 1:], start=top + 2):
                cells = {h: values[header.index(clean(h))] for h in HEADER if clean(h) in header}
                where = f"{path.name}「{ws.title}」{n}行目"
                key, name, memo = clean(cells[KEY]), clean(cells["業務"]), clean(cells[MEMO])
                if not any(clean(v) for v in values):
                    continue
                if key == NO_TASK:
                    if memo:
                        notes.append(f"{ws.title}「{name}」: {memo}")
                    continue
                t = tasks.get(key)
                # 別の日の質問票や、行がずれた表を取り違えないよう、名前も確かめる
                if t is None or clean(t.name) != name:
                    errors.append(f"{where}: 業務「{name}」と{KEY}「{key}」が、このデータの業務と合わない")
                    continue
                asked.setdefault(key, ws.title)
                changes, moved, wrong = _read_row(cells, t, owners, schema.is_meal(t), words)
                errors += [f"{where}({name}): {w}" for w in wrong]
                if memo:
                    notes.append(f"{ws.title}「{name}」: {memo}")
                if wrong or changes is None:
                    continue
                fix = Fix(task_id=key, keep=not changes, **changes,
                          reason=f"質問票の回答({ws.title})" + (f": {memo}" if memo else ""))
                same = {"reason"}
                if key in fixes and fixes[key].model_dump(exclude=same) != fix.model_dump(exclude=same):
                    errors.append(f"{where}({name}): 別の行かファイルにある回答と食い違う")
                elif key not in fixes:
                    fixes[key] = fix
                    adjusted += moved
        if not found:
            errors.append(f"{path.name}: 質問票のシートが見つからない")
    if errors:
        raise AnswerError(errors)
    return Answers(list(fixes.values()), Counter(tab for k, tab in asked.items() if k not in fixes),
                   adjusted, list(dict.fromkeys(notes)))
