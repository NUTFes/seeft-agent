"""正規化レイヤー統合パイプライン。

44th検証データ(1日分×全局/晴れ)を中間スキーマJSONへ変換する。
PoCスコープ(DESIGN.md): 1日分 × 全局 × 晴れ。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys

from .assignments import normalize_assignments
from .availability import apply_shift_absences, normalize_availability
from .persons import normalize_persons
from .schema import IntermediateSchema
from .slots import build_slots
from .tasks import build_capacity_dict, normalize_tasks

# 日付ラベル → シフト本体CSVのシート名
SHIFT_SHEET = {
    "1日目": "1日目_晴れ",
    "2日目": "2日目_晴れ",
    "準備日": "準備日",
}

# 実名を含む設定。リポジトリは公開なので、データと同じ git 管理外の場所に置く
LOCAL_CONFIG = "normalize.local.json"


def _sheet_csv(data_dir: str, sheet: str) -> str:
    """シート名からCSVを1つに決める。

    区切りは書き出し方で「ver0 - 名簿」「ver0__名簿」と揺れるため、両方を受け付ける。
    """
    base = os.path.join(glob.escape(data_dir), "44th_シフト_ver0")
    found = [f for sep in (" - ", "__") for f in glob.glob(f"{base}{sep}{sheet}.csv")]
    if len(found) != 1:
        raise FileNotFoundError(f"「{sheet}」のCSVが1つに決まりません({data_dir}): {found}")
    return found[0]


def _load_local_config(data_dir: str) -> dict:
    path = os.path.join(data_dir, LOCAL_CONFIG)
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _mark_rest_exempt(people, names: list[str]) -> None:
    by_name = {p.name: p for p in people}
    unknown = [n for n in names if n not in by_name]
    if unknown:
        raise ValueError(f"{LOCAL_CONFIG} の rest_exempt_names が名簿にない: {unknown}")
    for n in names:
        by_name[n].is_rest_exempt = True


def build_schema(data_dir: str, day: str, weather: str = "晴れ") -> IntermediateSchema:
    config = _load_local_config(data_dir)

    people = normalize_persons(_sheet_csv(data_dir, "名簿"))
    _mark_rest_exempt(people, config.get("rest_exempt_names", []))
    tasks_all = normalize_tasks(_sheet_csv(data_dir, "全タスク"), people)
    # PoCスコープ: 当日 × 指定天気のタスクに絞る
    tasks = [t for t in tasks_all
             if (t.day == day or t.day is None) and (weather in t.weather)]
    slots = build_slots(day)
    shift_csv = _sheet_csv(data_dir, SHIFT_SHEET[day])
    availability = normalize_availability(
        os.path.join(glob.escape(data_dir), "0*_44th_*シフト希望*.csv"), people,
        day_filter=day,
        backfill_names=config.get("availability_backfill_names"),
        backfill_shift_csv=shift_csv)
    assignments = normalize_assignments(shift_csv, day, people, tasks, tasks_all)
    absences = apply_shift_absences(availability, assignments)
    missing = {x.person_id for x in people} - {a.person_id for a in availability}

    cap = build_capacity_dict(people)
    schema = IntermediateSchema(
        people=people, tasks=tasks, slots=slots,
        availability=availability, assignments=assignments,
        meta={
            "source": "44th",
            "scope": {"day": day, "weather": weather},
            "capacity_by_bureau": cap,
            "counts": {
                "people": len(people),
                "tasks_in_scope": len(tasks),
                "tasks_total": len(tasks_all),
                "slots": len(slots),
                "availability": len(availability),
                "assignments": len(assignments),
            },
            "people_without_availability": sorted(missing),
            "absences_from_shift": absences,
            "fixes": {
                "staff_invariant_fixed": [
                    {"task": t.name, **t.staff_raw["fixed"]}
                    for t in tasks_all if t.staff_raw.get("fixed")
                ],
            },
        },
    )
    return schema


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="./docs")
    ap.add_argument("--day", default="1日目")
    ap.add_argument("--weather", default="晴れ")
    ap.add_argument("--out", default=None,
                    help="省略時は ./out/intermediate_44th_<day>_<weather>.json")
    args = ap.parse_args()

    schema = build_schema(args.data, args.day, args.weather)
    out = args.out or f"./out/intermediate_44th_{args.day}_{args.weather}.json"
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(schema.model_dump(mode="json"), f, ensure_ascii=False, indent=2)

    c = schema.meta["counts"]
    print(f"✓ wrote {out}")
    print(f"  people={c['people']} tasks_in_scope={c['tasks_in_scope']}/{c['tasks_total']} "
          f"slots={c['slots']} availability={c['availability']} assignments={c['assignments']}")
    missing = schema.meta["people_without_availability"]
    if missing:
        print(f"  ⚠ 希望データがない人: {len(missing)}名 {missing} "
              f"({LOCAL_CONFIG} の availability_backfill_names を確認)", file=sys.stderr)
    fixes = schema.meta["fixes"]["staff_invariant_fixed"]
    if fixes:
        print(f"  staff整合化: {len(fixes)}件 {[x['task'] for x in fixes]}")


if __name__ == "__main__":
    main()
