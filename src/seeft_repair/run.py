"""手で直したシフト表の、直したところを固定したまま、起きた問題をほかの人を動かして直す。

    uv run python -m seeft_repair.run 中間スキーマJSON 直す前のシフトJSON 直した表(.xlsx/.csv)
        [--out 組み直した表.xlsx] [--save-shift 組み直したシフトJSON] [--report 結果.txt]

結果は新しいファイルに書く。直した表は書き換えないので、気に入らなければ使わなければよい。
--save-shift のファイルには固定したセルも残る。次に直すときに「直す前のシフト」として渡すと、
前に直したところも動かさない。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path

from seeft_eval.context import EvalContext
from seeft_eval.report import load_pins, load_shift, save_shift
from seeft_export.review import (
    SHOWN, TableError, changed_cells, describe, find_problems, read_edited, review, spans, totals, worse_problems)
from seeft_export.table import WRITERS, ShiftTable, add_out_argument, check_new_files, write_xlsx
from seeft_normalize.schema import Assignment, IntermediateSchema

from .solver import Repair, repair


def _by_hand(key: tuple, pinned: set[tuple[str, str]], ctx: EvalContext) -> bool:
    """固定したセルを動かさないかぎり直らない問題か。key は find_problems のもの。"""
    order = list(ctx.slots)
    kind, *rest = key
    if kind == "availability":
        return (rest[0], order[rest[1]]) in pinned
    if kind == "level_fit" and len(rest) == 3:
        return (rest[1], order[rest[2]]) in pinned
    if kind in ("person", "member"):  # 人数の決まり(pid がない)は、ほかの人を動かせば守れることがある
        return rest[2] is not None and any((rest[2], sid) in pinned for sid in order)
    if kind == "outside":
        return (rest[1], rest[2]) in pinned
    if kind == "staff_max":
        return any((pid, order[rest[1]]) in pinned for pid in ctx.members.get((rest[0], order[rest[1]]), ()))
    if kind == "meal":
        return any((rest[1], sid) in pinned for sid in ctx.active_slots(ctx.tasks[rest[0]]))
    return False


def _moved_meals(ctx: EvalContext, edited: EvalContext) -> list[str]:
    """食事がなくなって入れ直した人も含む。"""
    order, out = list(ctx.slots), []
    for tid in sorted(ctx.meals):
        for pid, p in ctx.people.items():
            was, now = ([i for i, s in enumerate(order) if pid in c.members.get((tid, s), ())] for c in (edited, ctx))
            if now and now != was:
                out.append(f"{p.name}({p.bureau}): {ctx.tasks[tid].name} "
                           f"{spans(was, ctx) if was else 'なし'} → {spans(now, ctx)}")
    return out


def explain(schema: IntermediateSchema, before: list[Assignment], edited: list[Assignment],
            result: Repair, pinned: set[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    """(見出し, 行) の並び。"""
    ctx = EvalContext(schema, result.shift)
    was, mid, now = (find_problems(schema, s) for s in (before, edited, result.shift))
    broke, left = worse_problems(was, mid), worse_problems(was, now)
    lines = lambda keys, found: describe([(found[k], was.get(k)) for k in keys], ctx)
    hand, tool = review(schema, before, edited), review(schema, edited, result.shift)
    rules = [k for k in left if not left[k].rest]
    why = ("ほかの業務や食事を今より悪くせずに直す方法がない" if result.proven else
           "計算を途中で打ち切ったので、まだ直せるかもしれない")
    count = lambda r: f"{r.n_people}人・{r.n_cells}コマ" if r.n_cells else "なし"
    meals = _moved_meals(ctx, EvalContext(schema, edited))
    return [
        (f"手で直したところ: {count(hand)}", hand.changes),
        (f"組み直しで動かしたところ: {count(tool)}", tool.changes),
        *([("組み直しで食事の時刻が変わった人", meals)] if meals else []),
        ("手直しで起きて、組み直しで解けた問題",
         lines([k for k, p in broke.items() if not p.rest and k not in left], mid)),
        ("残った問題(直したところ自体が原因。固定したので動かしていない)",
         lines([k for k in rules if _by_hand(k, pinned, ctx)], now)),
        (f"残った問題({why})", lines([k for k in rules if not _by_hand(k, pinned, ctx)], now)),
        ("休み方が直す前より悪くなった人", lines([k for k in left if left[k].rest], now)),
        ("全体(直す前 → 直した表 → 組み直した後)",
         totals(schema, [before, edited, result.shift], [was, mid, now]))]


def to_text(sections: Iterable[tuple[str, list[str]]], shown: int | None = None) -> str:
    out = []
    for title, lines in sections:
        out += ["", title if lines or "なし" in title else f"{title}: なし", *(f"  {x}" for x in lines[:shown])]
        if shown and len(lines) > shown:
            out.append(f"  …ほか{len(lines) - shown}件")
    return "\n".join(out[1:])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="シフトを作るのに使った中間スキーマ JSON")
    ap.add_argument("shift", help="直す前のシフトの JSON(表を書き出すのに使ったもの)")
    ap.add_argument("edited", help="直したシフト表。.xlsx か .csv")
    add_out_argument(ap, required=False)
    ap.add_argument("--save-shift", metavar="JSON", help="組み直したシフトと、固定したセルの JSON の出力先")
    ap.add_argument("--report", help="結果を省略せずに書く先")
    args = ap.parse_args()
    outs = [Path(p) for p in args.out or []]
    check_new_files(ap, outs, [args.save_shift, args.report])

    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    before = load_shift(args.shift)
    try:
        edited = read_edited(args.edited, schema, before)
    except TableError as e:
        sys.exit(f"✗ {e}")
    changed, earlier = changed_cells(schema, before, edited), load_pins(args.shift)
    if not changed:
        sys.exit("✗ 直したところがない。直す前のシフトと、直した表のファイルを確認する")
    pinned = changed | earlier
    result = repair(schema, before, edited, pinned)
    sections = explain(schema, before, edited, result, pinned)
    if not result.slots:
        print("手直しで新しい問題は起きていない。組み直しは不要\n")
    print(to_text(sections, SHOWN))
    if kept := len(earlier - changed):
        print(f"\n前の回までに直した{kept}コマも固定した")
    print()
    table = ShiftTable(schema, result.shift)
    for path in outs:
        if path.suffix.lower() == ".xlsx":
            write_xlsx(path, table, to_text(sections).splitlines())
        else:
            WRITERS[path.suffix.lower()](path, table)
    if args.save_shift:
        save_shift(args.save_shift, result.shift, pinned)
    if args.report:
        Path(args.report).write_text(to_text(sections) + "\n", encoding="utf-8")
    for path in filter(None, [*outs, args.save_shift, args.report]):
        print(f"✓ wrote {path}")


if __name__ == "__main__":
    main()
