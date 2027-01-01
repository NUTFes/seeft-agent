"""手で直したシフト表を読み、直す前と比べて、良くなった点と新しく起きた問題を知らせる。

    uv run python -m seeft_export.review 中間スキーマJSON 直す前のシフトJSON 直した表(.xlsx/.csv)
        [--out 作り直した表.xlsx] [--save-shift 直したシフトJSON] [--report 結果.txt]

知らせるだけで、自動では直さない。直したところを残してほかの人を動かすのは seeft_repair.run。
読めないセルが1つでもあれば、場所を全部挙げて止まる。
業務名の書き間違いを「外部の予定で不在」と読むと、問題が見えなくなるため。
"""

from __future__ import annotations

import argparse
import difflib
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from openpyxl import load_workbook

from seeft_eval.config import load_config
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import build_hard_constraints, run_hard_checks
from seeft_eval.member_rules import who_text
from seeft_eval.report import load_pins, load_shift, save_shift
from seeft_eval.soft_scores import is_rest_exempt, rest_pattern, run_soft_scores
from seeft_eval.violation import Violation
from seeft_normalize.schema import Assignment, AssignStatus, IntermediateSchema, Task
from seeft_normalize.source import (
    Issues, Sheet, clean, load_format, match_names, name_key, pad_time, read_table, time_columns)
from seeft_normalize.workbook import sheet_rows

from .table import (
    FROM_SHIFT, PEOPLE_SHEET, WRITERS, ShiftTable, add_out_argument, check_new_files, short_time)

HOUR = 4             # コマ数
MANY_CHANGES = 0.2   # 変わったセルの割合がこれを超えたら、比べる相手を間違えていないか確かめてもらう
MANY_UNKNOWN = 20    # 知らない業務名がこれより多ければ、別の日の表とみなす
SHOWN = 30           # 画面に出す件数。--report には全部書く
SOFT_NAMES = {"S1": "拘束の少なさ", "S2": "適性人数との近さ", "S3": "休憩", "S4": "移動時間", "S5": "引き継ぎ",
              "S6": "負担の均等さ", "S7": "連続稼働の短さ", "S8": "休憩の公平さ", "S9": "細切れの少なさ"}


class TableError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("シフト表を読めない:\n" + "\n".join(f"- {e}" for e in errors))


# ---- 読み込み ----

def _read_xlsx(path: Path, name_headers: set[str]) -> Sheet:
    try:
        wb = load_workbook(path, data_only=True)
    except Exception as e:  # openpyxl は壊れ方によって違う例外を出す
        raise TableError([f"{path.name}: Excel ファイル(.xlsx)として開けない({type(e).__name__})"]) from e
    found = {}
    for ws in wb.worksheets:
        rows = sheet_rows(ws)
        if any(name_headers & {clean(c) for c in r} and any(map(pad_time, r)) for r in rows[:10]):
            found[ws.title] = rows
    if len(found) > 1 and PEOPLE_SHEET in found:
        found = {PEOPLE_SHEET: found[PEOPLE_SHEET]}
    if len(found) != 1:
        raise TableError([f"{path.name}: シフト表のシートが{len(found)}枚あり、どれを読むか決められない: "
                          + "、".join(found) if found else
                          f"{path.name}: シフト表(「名前」と時刻の見出しがある)のシートが見つからない"])
    return Sheet(path.name, next(iter(found.values())))


def read_edited(path: str | Path, schema: IntermediateSchema,
                before: Iterable[Assignment]) -> list[Assignment]:
    """直した表を割り当てに戻す。before は、その表を書き出したときのシフト。"""
    path, before = Path(path), list(before)
    fmt, issues = load_format(), Issues()
    source = (_read_xlsx(path, {clean(a) for a in fmt.columns["grid"]["name"]})
              if path.suffix.lower() == ".xlsx" else path)
    df = read_table(source, "grid", fmt, issues)
    if df is None:
        raise TableError(issues.errors)
    cols = time_columns(df)
    table = ShiftTable(schema, before)
    slots = list(table.ctx.slots.values())
    errors = list(issues.errors)
    if lost := [short_time(s.time) for s in slots if s.index not in cols.values()]:
        errors.append(f"時刻の列がない: {'、'.join(lost[:6])}" + ("など" if len(lost) > 6 else ""))
    pids = match_names(df, schema.people, path, Issues())  # 知らない名前は、下でまとめて知らせる
    known = {name_key(p.name) for p in schema.people}
    errors += [f"名簿にない名前: {clean(v)}" for v in df["name"] if name_key(v) not in known]
    errors += [f"{p.name} の行が{n}つある" if n else f"{p.name} の行がない"
               for p in schema.people if (n := pids.count(p.person_id)) != 1]
    if errors:
        raise TableError(errors)

    reader = _CellReader(table, {clean(w) for w in fmt.words.absent})
    old = {(a.person_id, a.slot_id): a for a in before}
    out = []
    for pid, row in zip(pids, df.to_dict("records")):
        cells = {idx: str(row[c] or "").strip() for c, idx in cols.items()}
        for i, slot in enumerate(slots):
            text, was = cells[slot.index], old.get((pid, slot.slot_id))
            if clean(text) == clean(table.cells[pid][i][0]):
                out.append(was or Assignment(person_id=pid, slot_id=slot.slot_id,
                                             status=AssignStatus.unassigned))
            else:
                out.append(reader.read(text, pid, slot.slot_id, was))
    if reader.unknown:
        raise TableError(reader.messages())
    return out


class _CellReader:
    """書き換えられたセルの文字を割り当てに戻す。読めないものは unknown に集める。"""

    def __init__(self, table: ShiftTable, absent: set[str]):
        self.ctx, words = table.ctx, table.words
        self.status = {clean(words["break"]): AssignStatus.break_,
                       clean(words["standby"]): AssignStatus.standby}
        self.tasks: dict[str, list[Task]] = {}
        for t in table.schema.tasks:
            if clean(t.name) not in self.status:
                self.tasks.setdefault(clean(t.name), []).append(t)
        # ほかの人の不在の理由として使われている文字も、不在と読む
        self.absent = (absent | {clean(words["unavailable"])} | {
            clean(text) for row in table.cells.values() for text, _, status in row
            if status == AssignStatus.unavailable}) - {""}
        self.unknown: dict[tuple[str, str], list[str]] = {}  # (文字, 理由) → 場所

    def read(self, text: str, pid: str, sid: str, was: Assignment | None) -> Assignment:
        def cell(status: AssignStatus, **kw) -> Assignment:
            return Assignment(person_id=pid, slot_id=sid, status=status, **kw)

        key, away = clean(text), (pid, sid) in self.ctx.unavailable
        if not key:  # 不在の理由を消しただけでは、出勤できることにならない
            return cell(AssignStatus.unavailable if away else AssignStatus.unassigned)
        if key in self.status:
            return cell(self.status[key])
        if key in self.tasks:
            same = self.tasks[key]
            if len(same) > 1:  # 同じ名前の業務は、直す前と同じものか、その時間にやっているものを選ぶ
                same = ([t for t in same if was and was.task_id == t.task_id]
                        or [t for t in same if sid in self.ctx.active_slots(t)])
            if len(same) == 1:
                return cell(AssignStatus.assigned, task_id=same[0].task_id)
            self._fail(text, "同じ名前の業務が2つ以上あり、どれか分からない", pid, sid)
        elif key not in self.absent:
            near = difflib.get_close_matches(key, self.tasks, n=1, cutoff=0.6)
            self._fail(text, f"「{self.tasks[near[0]][0].name}」のことか" if near else
                       "知らない業務名。不在にするなら「不可」と書く", pid, sid)
        return cell(AssignStatus.unavailable, raw=text)

    def _fail(self, text: str, why: str, pid: str, sid: str) -> None:
        self.unknown.setdefault((text, why), []).append(
            f"{self.ctx.people[pid].name} {short_time(self.ctx.slots[sid].time)}")

    def messages(self) -> list[str]:
        if len(self.unknown) > MANY_UNKNOWN:
            first = "、".join(f"「{text}」" for text, _ in list(self.unknown)[:5])
            return [f"知らない業務名が{len(self.unknown)}種類ある({first} など)。"
                    "別の日の表か、直す前のシフトのファイルが違うかもしれない"]
        return [f"「{text}」: {why}({'、'.join(at[:3])}" + (f" ほか{len(at) - 3}コマ" if len(at) > 3 else "") + ")"
                for (text, why), at in self.unknown.items()]


# ---- 比較 ----

@dataclass(frozen=True)
class Problem:
    subject: str          # 業務か人
    detail: str
    size: float = 1       # 大きいほど悪い
    slot: int | None = None  # コマの番号。1日を通した問題なら None
    amount: str = ""      # 「5名」など。前より良くなったか悪くなったかを書くときに使う
    rest: bool = False    # 休み方の問題。決まりの違反ではない


def find_problems(schema: IntermediateSchema, shift: list[Assignment]) -> dict[tuple, Problem]:
    ctx = EvalContext(schema, shift)
    order = {sid: i for i, sid in enumerate(ctx.slots)}
    rules = {c.constraint_id: c for c in build_hard_constraints(schema)}
    who = lambda pid: f"{ctx.people[pid].name}({ctx.people[pid].bureau})"
    out: dict[tuple, Problem] = {}
    for v in run_hard_checks(schema, shift).violations:
        task, slot = ctx.tasks.get(v.task_id), order.get(v.slot_id)
        params = rules[v.constraint_id].params
        pid = v.cells[0][0] if v.cells else None
        if v.type in ("staff_min", "staff_max"):
            n, low = len(v.cells), v.type == "staff_min"
            out[v.type, v.task_id, slot] = Problem(
                task.name, f"{'最低' if low else '最大'}{params['n']}名に対して{n}名",
                abs(params["n"] - n), slot, f"{n}名")
        elif v.type == "availability":
            reason = (ctx.unavailable[pid, v.slot_id] or "").removeprefix(FROM_SHIFT)
            out[v.type, pid, slot] = Problem(who(pid), f"出勤できない時間に仕事が入っている(理由: {reason or 'なし'})",
                                             slot=slot)
        elif v.type == "level_fit" and params["level"] == 3:
            out[v.type, v.task_id, pid, slot] = Problem(
                task.name, f"{params['owner_bureau']}の人だけの業務に、{who(pid)}が入っている", slot=slot)
        elif v.type == "level_fit":
            out[v.type, v.task_id, slot] = Problem(task.name, f"{params['owner_bureau']}の人が1人もいない", slot=slot)
        elif v.type == "meal":
            out[v.type, v.task_id, pid] = Problem(who(pid), f"{task.name}の時間がない")
        elif v.type == "person":
            key, problem = _person_problem(v, params, ctx, slot, who)
            out[key] = problem
        elif v.type == "member":
            who_, bound, n = who_text(params["who"]), params["bound"], len(v.cells)
            if bound in ("all", "none"):
                out[v.type, v.constraint_id, slot, pid] = Problem(
                    task.name, f"{who_}{'だけの' if bound == 'all' else 'を入れない'}業務に、{who(pid)}が入っている", slot=slot)
            else:
                want = {"min": "{}人以上", "max": "{}人まで", "exact": "ちょうど{}人"}[bound].format(params["n"])
                out[v.type, v.constraint_id, slot, None] = Problem(
                    task.name, f"{who_}を{want}にする決まりに対して{n}人", abs(params["n"] - n), slot, f"{n}人")
        else:
            out[v.type, v.constraint_id, v.message] = Problem(v.type, v.message, slot=slot)
    windows = {t.task_id: set(ctx.active_slots(t)) for t in ctx.tasks.values() if t.start_time and t.end_time}
    for (tid, sid), members in ctx.members.items():
        if tid in windows and sid not in windows[tid]:
            t = ctx.tasks[tid]
            for pid in members:
                out["outside", tid, pid, sid] = Problem(
                    t.name, f"業務の時間({short_time(t.start_time)}〜{short_time(t.end_time)})の外に、"
                            f"{who(pid)}が入っている", slot=order[sid])

    config = load_config()
    limit, block, want = (config.fatigue.max_consecutive_slots, config.break_.block_len_slots,
                          config.break_.min_blocks)
    for pid in ctx.workers:
        stretches, breaks = rest_pattern(ctx.day(pid))
        if (longest := max(stretches)) > limit:
            hours = f"{longest / HOUR:g}時間"
            out["overwork", pid] = Problem(who(pid), f"1時間以上の休みなしに{hours}働く(上限{limit / HOUR:g}時間)",
                                           longest, amount=hours, rest=True)
        got = sum(n // block for n in breaks)
        if got < want and not is_rest_exempt(ctx.people[pid]):
            out["break", pid] = Problem(who(pid), f"{block / HOUR:g}時間の休憩が{got}回(目安{want}回)",
                                        want - got, amount=f"{got}回", rest=True)
    return out


def _person_problem(v: Violation, params: dict, ctx: EvalContext, slot: int | None,
                    who: Callable[[str], str]) -> tuple[tuple, Problem]:
    """特定の人の決まり。キーの最後は、all なら人、any なら None、none なら入れない人。"""
    pid = v.cells[0][0] if v.cells else None
    name = ctx.tasks[v.task_id].name if v.task_id in ctx.tasks else "仕事"
    key = ("person", v.constraint_id, slot, pid)
    if params["bound"] == "all":
        minutes = len(v.cells) * 15
        extra = f"(離れてよいのは{leave * 15}分まで)" if (leave := params.get("leave", 0)) else ""
        order = list(ctx.slots)
        times = "、".join(spans(at, ctx) for _, at in _runs(((), order.index(s)) for _, s in v.cells))
        return key, Problem(name, f"入れる決まりの{who(pid)}が、{times}にいない{extra}", minutes, amount=f"{minutes}分")
    if params["bound"] == "any":
        return key, Problem(name, f"{'・'.join(who(p) for p in params['people'])}が1人もいない", slot=slot)
    return key, Problem(name, f"入れない決まりの{who(pid)}が入っている", slot=slot)


def worse_problems(was: dict[tuple, Problem], now: dict[tuple, Problem]) -> dict[tuple, Problem]:
    """now にあって、was にないか、was より悪くなった問題。"""
    return {k: p for k, p in now.items() if k not in was or p.size > was[k].size}


def spans(slots: list[int], ctx: EvalContext) -> str:
    """連続しているコマ番号の範囲を「10:00〜11:00」にする。"""
    times = [s.time for s in ctx.slots.values()] + ["24:00"]
    return f"{short_time(times[slots[0]])}〜{short_time(times[slots[-1] + 1])}"


def _runs(items: Iterable[tuple[tuple, int]]) -> Iterator[tuple[tuple, list[int]]]:
    """(内容, コマ) を、内容が同じで続いているコマごとにまとめる。"""
    items = sorted(items, key=lambda x: (tuple(map(str, x[0])), x[1]))
    for (what, _), g in groupby(enumerate(items), key=lambda x: (x[1][0], x[1][1] - x[0])):
        yield what, [slot for _, (_, slot) in g]


def describe(rows: list[tuple[Problem, Problem | None]], ctx: EvalContext) -> list[str]:
    """(問題, もう一方のシフトでの同じ問題) を、時間をまとめて文にする。"""
    def text(p: Problem, was: Problem | None) -> str:
        return p.detail + (f" ← 前は{was.amount}" if was and was.amount else "")
    timed = _runs(((p.subject, text(p, w)), p.slot) for p, w in rows if p.slot is not None)
    lines = [(slots[0], f"{what[0]} {spans(slots, ctx)}: {what[1]}") for what, slots in timed]
    return [x for _, x in sorted(lines)] + sorted(
        f"{p.subject}: {text(p, w)}" for p, w in rows if p.slot is None)


def _changes(old: ShiftTable, new: ShiftTable) -> list[tuple[tuple[str, str, str], int]]:
    """((person_id, 前の文字, 後の文字), コマの番号)"""
    return [((pid, a[0] or "空き", b[0] or "空き"), i)
            for pid in old.cells for i, (a, b) in enumerate(zip(old.cells[pid], new.cells[pid]))
            # 同じ名前の別の業務に変わったときも、変更として数える
            if (a[0], a[1] and a[1].task_id) != (b[0], b[1] and b[1].task_id)]


def changed_cells(schema: IntermediateSchema, before: Iterable[Assignment],
                  after: Iterable[Assignment]) -> set[tuple[str, str]]:
    old = ShiftTable(schema, list(before))
    order = list(old.ctx.slots)
    return {(pid, order[i]) for (pid, _, _), i in _changes(old, ShiftTable(schema, list(after)))}


@dataclass
class Review:
    changes: list[str]
    n_cells: int
    n_people: int
    total_cells: int
    new: list[str]
    solved: list[str]
    new_rest: list[str]
    solved_rest: list[str]
    filled: list[str]      # 人数が未定の業務に入った人
    totals: list[str]

    def text(self, shown: int | None = None) -> str:
        def section(title: str, lines: list[str]) -> list[str]:
            cut = lines[:shown]
            more = [f"  …ほか{len(lines) - len(cut)}件"] if len(cut) < len(lines) else []
            return ["", f"{title}: " + (f"{len(lines)}件" if lines else "なし"), *(f"  {x}" for x in cut), *more]
        if not self.n_cells:
            return "変更なし"
        head = [f"変更: {self.n_people}人・{self.n_cells}コマ"]
        if self.n_cells > MANY_CHANGES * self.total_cells:
            head.append("  ⚠ 変更がとても多い。直す前のシフトのファイルが違わないか確認する")
        return "\n".join([
            *head, *(f"  {x}" for x in self.changes[:shown]),
            *([f"  …ほか{len(self.changes) - shown}件"] if shown and len(self.changes) > shown else []),
            *section("新しく起きた問題・悪くなった問題", self.new),
            *section("なくなった問題・良くなった問題", self.solved),
            *section("休み方が悪くなった人", self.new_rest),
            *section("休み方が良くなった人", self.solved_rest),
            *(section("人数が未定の業務に入った人数", self.filled) if self.filled else []),
            "", "全体(直す前 → 直した後)", *(f"  {x}" for x in self.totals)])


def review(schema: IntermediateSchema, before: Iterable[Assignment],
           after: Iterable[Assignment]) -> Review:
    before, after = list(before), list(after)
    old, new = ShiftTable(schema, before), ShiftTable(schema, after)
    ctx = new.ctx
    changed = _changes(old, new)
    was, now = find_problems(schema, before), find_problems(schema, after)
    worse = [(p, was.get(k)) for k, p in worse_problems(was, now).items()]
    # 良くなったがまだ残る問題は今の状態を、なくなった問題は前の状態を書く
    better = [(now[k], p) if k in now else (p, None) for k, p in was.items()
              if k not in now or now[k].size < p.size]
    pick = lambda rows, rest: describe([r for r in rows if r[0].rest == rest], ctx)
    gone = lambda rest: [f"解消: {x}" for x in pick([r for r in better if r[1] is None], rest)] + [
        f"改善: {x}" for x in pick([r for r in better if r[1]], rest)]
    filled = []
    for tid in sorted(ctx.undecided):
        n = [len(ctx.members.get((tid, s), ())) for s in ctx.slots]
        if any(n) and any(ctx.members.get((tid, s), set()) != old.ctx.members.get((tid, s), set())
                          for s in ctx.slots):
            filled.append(f"{ctx.tasks[tid].name}: 最大{max(n)}名")
    return Review(
        changes=[f"{ctx.people[pid].name}({ctx.people[pid].bureau}) {spans(slots, ctx)}: {a} → {b}"
                 for (pid, a, b), slots in sorted(_runs(changed), key=lambda x: (x[0][0], x[1][0]))],
        n_cells=len(changed), n_people=len({x[0][0] for x in changed}),
        total_cells=len(ctx.people) * len(ctx.slots),
        new=pick(worse, False), solved=gone(False), new_rest=pick(worse, True), solved_rest=gone(True),
        filled=filled, totals=totals(schema, [before, after], [was, now]))


def totals(schema: IntermediateSchema, shifts: list[list[Assignment]],
           found: list[dict[tuple, Problem]]) -> list[str]:
    """shifts を順に並べて比べる。found は、それぞれの find_problems の結果。"""
    arrow = lambda values: " → ".join(map(str, values))
    count = lambda *kinds: arrow(sum(k[0] in kinds for k in x) for x in found)
    hard = arrow(sum(not p.rest and k[0] != "outside" for k, p in x.items()) for x in found)
    soft = [run_soft_scores(schema, shift) for shift in shifts]
    moved = []
    for items in zip(*(s.items for s in soft)):
        points = [f"{x.points:.1f}" for x in items]
        if len(set(points)) > 1:
            moved.append(f"{SOFT_NAMES[items[0].constraint_id]} {arrow(points)}")
    return [
        f"最低人数の不足: {count('staff_min')}か所(業務 × 15分)",
        f"決まりの違反の合計(不足を含む): {hard}件",
        f"休憩が目安に足りない人: {count('break')}名",
        f"休みなしに働く時間が上限を超える人: {count('overwork')}名",
        f"soft スコア: {arrow(f'{s.score:.1f}' for s in soft)}" + (f"({'、'.join(moved)})" if moved else "")]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="シフトを作るのに使った中間スキーマ JSON")
    ap.add_argument("shift", help="直す前のシフトの JSON(表を書き出すのに使ったもの)")
    ap.add_argument("edited", help="直したシフト表。.xlsx か .csv")
    add_out_argument(ap, required=False)
    ap.add_argument("--save-shift", metavar="JSON", help="直した内容のシフト JSON の出力先")
    ap.add_argument("--report", help="結果を省略せずに書く先")
    args = ap.parse_args()
    outs = [Path(p) for p in args.out or []]
    check_new_files(ap, outs, [args.save_shift, args.report])

    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    before = load_shift(args.shift)
    try:
        after = read_edited(args.edited, schema, before)
    except TableError as e:
        sys.exit(f"✗ {e}")
    result = review(schema, before, after)
    print(result.text(SHOWN))
    print()
    table = ShiftTable(schema, after)
    for path in outs:
        WRITERS[path.suffix.lower()](path, table)
    if args.save_shift:
        save_shift(args.save_shift, after, load_pins(args.shift) | changed_cells(schema, before, after))
    if args.report:
        Path(args.report).write_text(result.text() + "\n", encoding="utf-8")
    for path in filter(None, [*outs, args.save_shift, args.report]):
        print(f"✓ wrote {path}")


if __name__ == "__main__":
    main()
