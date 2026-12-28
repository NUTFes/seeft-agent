"""正規化レイヤー統合パイプライン。

1日分 × 全局 × 1天気の元データ(CSV)を中間スキーマJSONへ変換する。
元データの書式は source_format.yaml(既定は 44th)と、データの場所の format.yaml で決まる。
組み終わったシフトのCSVは、なくてもよい(これから作る年にはまだないため)。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import unicodedata
from collections import Counter
from pathlib import Path

from .assignments import normalize_assignments
from .availability import apply_shift_absences, normalize_availability
from .past import add_past_staff
from .persons import normalize_persons
from .schema import IntermediateSchema
from .slots import build_slots
from .source import (
    Issues, SourceError, SourceFormat, find_files, find_one, load_format, name_key)
from .tasks import build_capacity_dict, normalize_tasks

# 実名を含む設定。リポジトリは公開なので、データと同じ git 管理外の場所に置く
LOCAL_CONFIG = "normalize.local.json"


def _load_local_config(data_dir: str) -> dict:
    path = os.path.join(data_dir, LOCAL_CONFIG)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _mark_rest_exempt(people, names: list[str], issues: Issues) -> None:
    by_name = {name_key(p.name): p for p in people}
    for n in names:
        if person := by_name.get(name_key(n)):
            person.is_rest_exempt = True
        elif people:
            issues.error(f"{LOCAL_CONFIG} の rest_exempt_names が名簿にない: {n}")


def build_schema(data_dir: str | Path, day: str, weather: str = "晴れ",
                 fmt: SourceFormat | None = None, issues: Issues | None = None,
                 past: IntermediateSchema | None = None) -> IntermediateSchema:
    """元データを読む。読めないところがあれば、全部集めてから SourceError で知らせる。

    止めるほどではない問題は issues.warnings と meta["input_warnings"] に入る。
    past は、人数の決まっていない業務の実績を引くための、過去の年の中間スキーマ。
    省略時は、このデータに組み終わったシフトがあればそれを使う。
    """
    fmt = fmt or load_format(data_dir)
    issues = issues if issues is not None else Issues()
    config = _load_local_config(str(data_dir))
    for value, known, label in [(day, fmt.days, "日"), (weather, fmt.weathers, "天気")]:
        if value not in known:
            issues.error(f"{label}の指定「{value}」が、知っているもの({'・'.join(known)})でない")

    roster = find_one(data_dir, fmt.files.roster, "名簿", fmt, issues)
    master = find_one(data_dir, fmt.files.tasks, "全タスク", fmt, issues)
    shift_names = fmt.files.shift.get(day, [])
    find_shift = lambda w: find_one(data_dir, [p.replace("{weather}", w) for p in shift_names],
                                    "シフト", fmt, issues, required=False)
    shift_csv, other_csv = find_shift(weather), None  # other_csv は別の天気のシフト
    if shift_csv and weather not in (name := unicodedata.normalize("NFC", shift_csv.name)):
        # 別の天気のシフトを黙って比較の基準にすると、違う業務と比べることになる
        if any(w in name for w in fmt.weathers):
            shift_csv, other_csv = None, shift_csv
        elif weather != fmt.weathers[0]:
            issues.note(f"シフトのファイル名に天気がない。「{weather}」のものとして読む", name)
    elif not shift_csv and any("{weather}" in p for p in shift_names):
        other_csv = next(filter(None, (find_shift(w) for w in fmt.weathers if w != weather)), None)
    if other_csv:
        issues.note(f"「{weather}」のシフトがない。別の天気のシフトから、不在だけを引き継ぐ",
                    unicodedata.normalize("NFC", other_csv.name))
    wishes = find_files(data_dir, fmt.files.wishes, fmt.edition)
    if not wishes:
        issues.error("希望のファイルが1つもない。探した名前: " + "、".join(
            p.replace("{edition}", str(fmt.edition)) for p in fmt.files.wishes))

    people = normalize_persons(roster, fmt, issues) if roster else []
    _mark_rest_exempt(people, config.get("rest_exempt_names", []), issues)
    tasks_all = normalize_tasks(master, people, fmt, issues) if master else []
    # スコープ: 当日 × 指定天気のタスクに絞る
    tasks = [t for t in tasks_all if t.day in (day, None) and weather in t.weather]
    if tasks_all and not tasks:
        issues.error(f"「{day}」「{weather}」のタスクが1つもない")
    for name, n in Counter(t.name for t in tasks).items():
        if n > 1 and not shift_csv:  # シフトがあるときは normalize_assignments が止める
            issues.note("同じ日に同じ名前のタスクがある。別々のタスクとして扱う", name)
    availability = normalize_availability(
        wishes, people, day, fmt, issues,
        backfill_names=config.get("availability_backfill_names"), backfill_shift_csv=shift_csv or other_csv)
    assignments, absences = [], 0
    if shift_csv:
        assignments = normalize_assignments(shift_csv, day, people, tasks, tasks_all, fmt, issues)
        absences = apply_shift_absences(availability, assignments)
    else:
        issues.note("組み終わったシフトがない。過去のシフトとの比較はできない")
        if other_csv:  # 天気が違うと業務も違うので、割り当ては捨てて不在だけを使う
            absences = apply_shift_absences(availability, normalize_assignments(
                other_csv, day, people, [], tasks_all, fmt, issues))

    known = {a.person_id for a in availability}
    missing = [p for p in people if p.person_id not in known]
    size = Counter(p.bureau for p in people)
    if availability:
        for bureau, n in Counter(p.bureau for p in missing).items():
            issues.note(f"希望データがない人。{LOCAL_CONFIG} の availability_backfill_names か、"
                        "希望ファイルの不足を確認する", f"{bureau} {size[bureau]}人中{n}人")
    if past and not past.assignments:
        issues.error("過去の中間スキーマに、組み終わったシフトが入っていない")
    if past and (was := past.meta.get("scope", {}).get("day")) != day:
        issues.error(f"過去の中間スキーマが別の日のもの: {was}(作るのは{day})")
    issues.stop_if_errors()

    schema = IntermediateSchema(
        people=people, tasks=tasks, slots=build_slots(day),
        availability=availability, assignments=assignments,
        meta={
            "source": fmt.source,
            "scope": {"day": day, "weather": weather},
            "status_words": sorted({*fmt.words.break_, *fmt.words.standby}),
            "cell_words": {"break": fmt.words.break_[0], "standby": fmt.words.standby[0],
                           "unavailable": fmt.words.absent[0]},
            "meal_words": fmt.words.meal,
            "meal_slots": fmt.meal_slots,
            "cross_bureaus": fmt.cross_bureaus,
            "capacity_by_bureau": build_capacity_dict(people),
            "counts": {
                "people": len(people),
                "tasks_in_scope": len(tasks),
                "tasks_total": len(tasks_all),
                "slots": len(build_slots(day)),
                "availability": len(availability),
                "assignments": len(assignments),
            },
            "people_without_availability": sorted(p.person_id for p in missing),
            "absences_from_shift": absences,
            "fixes": {
                "staff_invariant_fixed": [
                    {"task": t.name, **t.staff_raw["fixed"]}
                    for t in tasks_all if t.staff_raw.get("fixed")
                ],
            },
        },
    )
    if past or assignments:
        for name in add_past_staff(schema, past or schema):
            issues.note("人数が決まっておらず、過去のシフトに同じ名前の業務もない", name)
    schema.meta["input_warnings"] = issues.warnings
    return schema


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="./docs")
    ap.add_argument("--day", default="1日目")
    ap.add_argument("--weather", default="晴れ")
    ap.add_argument("--edition", type=int, help="回(45 など)。省略時は format.yaml か 44")
    ap.add_argument("--format", help="書式の YAML。省略時は <data>/format.yaml があれば使う")
    ap.add_argument("--past", metavar="JSON",
                    help="過去の年の、同じ日の中間スキーマ。人数の決まっていない業務の実績を引く")
    ap.add_argument("--check", action="store_true", help="問題を挙げるだけで、出力しない")
    ap.add_argument("--out", default=None,
                    help="省略時は ./out/intermediate_<回>_<day>_<weather>.json")
    args = ap.parse_args()

    fmt = load_format(args.data, args.format, args.edition)
    issues = Issues()
    past = IntermediateSchema.model_validate_json(
        Path(args.past).read_text(encoding="utf-8")) if args.past else None
    try:
        schema = build_schema(args.data, args.day, args.weather, fmt, issues, past)
    except SourceError as e:
        print(f"✗ {e}", file=sys.stderr)
    for w in issues.warnings:
        print(f"⚠ {w}", file=sys.stderr)
    if issues.errors:
        sys.exit(1)

    c = schema.meta["counts"]
    summary = (f"  people={c['people']} tasks_in_scope={c['tasks_in_scope']}/{c['tasks_total']} "
               f"slots={c['slots']} availability={c['availability']} "
               f"assignments={c['assignments']}")
    if args.check:
        print(f"✓ 読み込める({fmt.source} {args.day} {args.weather})\n{summary}")
        return
    out = args.out or f"./out/intermediate_{fmt.source}_{args.day}_{args.weather}.json"
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(schema.model_dump(mode="json"), f, ensure_ascii=False, indent=2)
    print(f"✓ wrote {out}\n{summary}")
    fixes = schema.meta["fixes"]["staff_invariant_fixed"]
    if fixes:
        print(f"  staff整合化: {len(fixes)}件 {[x['task'] for x in fixes]}")


if __name__ == "__main__":
    main()
