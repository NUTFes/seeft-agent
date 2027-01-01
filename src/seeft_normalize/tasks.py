"""TASK 正規化: 全タスクCSV → Task[]。

DESIGN.md「正規化ルール / TASK」「人数列(min/opt/max)の数値化」準拠。
- 開始/終了時間: HH:MM ゼロ埋め(6:00→06:00)。空は None
- レベル: レベルN→int(N)。空は None
- 天気: 絵文字除去→[晴れ,雨] 配列(順序揺れ吸収)
- 日付: そのまま enum 値文字列。2つ以上あれば日ごとのタスクに分ける(task_id は同じ)
- 管轄局: 執行部/実行委員 は is_cross_bureau=True
- 人数: Maximum/気合い/全員 を「局→動員可能人数」辞書で解決
"""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

from .schema import Task, split_bureaus
from .source import Issues, SourceFormat, StaffWords, clean, pad_time, read_table

DAY_START = "06:00"  # シフト表の始まり
_LEVEL_RE = re.compile(r"(?:レベル|^Lv\.?|^)\s*(\d+)", re.IGNORECASE)


def build_capacity_dict(people) -> dict[str, int]:
    """名簿の Person[] から「局→動員可能人数」辞書を自動算出。

    DESIGN.md: 名簿からの自動算出をデフォルトとし運用で上書き可能。
    """
    cap: dict[str, int] = {}
    for p in people:
        for b in split_bureaus(p.bureau):  # 兼任の人は、どの局にも数える
            cap[b] = cap.get(b, 0) + 1
    cap["_ALL_"] = len(people)  # 実行委員全体
    return cap


def _level(v) -> int | None:
    """1〜3 以外は読めない値とする。書き間違いで、局の制限が黙って外れるのを防ぐため。"""
    m = _LEVEL_RE.search(clean(v))
    return n if m and (n := int(m.group(1))) in (1, 2, 3) else None


def _color(v) -> str | None:
    s = clean(v).lower()
    return s if re.fullmatch(r"#[0-9a-f]{6}", s) else None


def _count(v) -> int | None:
    """「5」「5人」「5名」を数にする。"""
    m = re.fullmatch(r"(\d+)(?:\.0)?\s*[人名]?", clean(v))
    return int(m.group(1)) if m else None


def _resolve_staff(raw, role: str, owner_bureau, cap: dict[str, int], words: StaffWords,
                   opt_fallback=None, explicit_max=None):
    """人数1セルを int へ解決。role は 'min'/'opt'/'max'。

    Maximum: 総動員系。局横断で人を借りる運用があり、明示値が局人数を
    超えるケースがあるため、上限は max(管轄局人数, 明示min/opt) とする
    (min<=opt<=max の不変条件を壊さないため)。explicit_max に同一タスクの
    明示数値の最大を渡す。
    """
    if raw is None or pd.isna(raw):
        return None
    if (n := _count(raw)) is not None:
        return n
    s = clean(raw).lower()
    said = lambda names: s in {clean(w).lower() for w in names}
    bureau_cap = cap.get(owner_bureau, cap.get("_ALL_", 0))
    if said(words.maximum):  # 総動員系
        upper = max(bureau_cap, explicit_max or 0)
        if role == "max":
            return upper
        if role == "min":
            return opt_fallback if opt_fallback is not None else upper
        return upper  # opt
    if said(words.effort):  # 何人かは分からない。最低・適性に数があれば、上限だけがないとみなす
        return max(bureau_cap, explicit_max) if role == "max" and explicit_max else None
    if said(words.everyone):  # 全体集合: min=opt=max=母集団
        return bureau_cap
    return None  # 未知の非数値


def normalize_tasks(tasks_csv: Path, people, fmt: SourceFormat, issues: Issues) -> list[Task]:
    df = read_table(tasks_csv, "tasks", fmt, issues)
    if df is None:
        return []
    cap = build_capacity_dict(people)
    owners = set(cap) | set(fmt.cross_bureaus)
    days = {clean(d): d for d in fmt.days}
    label = {key: names[0] for key, names in fmt.columns["tasks"].items()}

    tasks: list[Task] = []
    for i, row in df.iterrows():
        name = str(row["name"]).strip()

        def read(key: str, parse):
            """空欄は None。書いてあるのに読めない値は、空欄として扱って知らせる。"""
            raw = row.get(key)
            value = parse(raw) if clean(raw) else None
            # 「気合い」は質問票で聞くので、ここでは知らせない
            if clean(raw) and value is None and not (
                    key.endswith("_staff") and clean(raw) in map(clean, fmt.staff_words.effort)):
                issues.note(f"全タスクの「{label[key]}」に読めない値。空欄として扱う",
                            f"{clean(raw)}({name})")
            return value

        text = lambda key: str(row[key]).strip() if clean(row.get(key)) else None
        # 「1日目, 2日目」のように2つ以上の日があれば、日ごとに分ける
        written = [d for x in re.split(r"[、,，]", clean(row["day"])) if (d := x.strip())]
        if unknown := [d for d in written if d not in days]:
            # 日が分からないタスクは、どの日を作っても抜け落ちてしまう
            issues.error(f"全タスクの「{label['day']}」が、知っている日({'・'.join(fmt.days)})でない: "
                         f"{'、'.join(unknown)}({name})")
        owner = text("owner")
        if people and owner and owner not in owners:
            issues.note("全タスクの管轄が名簿の局にない。担当できる人がいない扱いになる",
                        f"{owner}({name})")

        cells = {k: row.get(f"{k}_staff") for k in ("min", "opt", "max")}
        # 同一タスク内の明示数値の最大。Maximum解決の下限保証に使う
        explicit_max = max((n for v in cells.values() if (n := _count(v)) is not None), default=0)
        opt = read("opt_staff", lambda v: _resolve_staff(
            v, "opt", owner, cap, fmt.staff_words, explicit_max=explicit_max))
        min_v = read("min_staff", lambda v: _resolve_staff(
            v, "min", owner, cap, fmt.staff_words, opt, explicit_max))
        max_v = read("max_staff", lambda v: _resolve_staff(
            v, "max", owner, cap, fmt.staff_words, opt, explicit_max))
        # 空の補完: min空→opt, max空→opt or min
        if min_v is None:
            min_v = opt
        if max_v is None:
            max_v = opt if opt is not None else min_v

        # 元データの入力ミス(min>opt>max の崩れ)を整合化。
        # 生値は staff_raw に保持済み。補正は staff_raw['fixed'] に記録。
        fixed = None
        if None not in (min_v, opt, max_v):
            lo, hi = min(min_v, opt, max_v), max(min_v, opt, max_v)
            new_min = min(min_v, opt)        # min は opt 以下に
            new_max = max(max_v, opt)        # max は opt 以上に
            new_min = min(new_min, new_max)  # 念のため min<=max
            if (new_min, new_max) != (min_v, max_v):
                fixed = {"from": [min_v, opt, max_v],
                         "to": [new_min, opt, new_max]}
                min_v, max_v = new_min, new_max
        elif None not in (min_v, max_v) and min_v > max_v:
            # 適性人数がないと、どちらが正しいか決められない。直さずに質問票で聞く
            issues.note("全タスクの最低人数が最大人数より多い。このままだと必ず人が足りない",
                        f"最低{min_v}・最大{max_v}({name})")

        start, end = read("start", pad_time), read("end", pad_time)
        if start and end and end < start and end < DAY_START:
            issues.note("翌日まで続く業務。24:00 までとみなす", f"{name} {start}〜{end}")
            end = "24:00"

        task = Task(
            task_id=f"T{i + 1:03d}",
            name=name,
            owner_bureau=owner,
            is_cross_bureau=(owner in fmt.cross_bureaus),
            level=read("level", _level),
            # 空欄は全天候。並び順は元データではなく設定の順に揃える
            weather=read("weather", lambda v: [w for w in fmt.weathers if w in clean(v)] or None)
            or list(fmt.weathers),
            start_time=start,
            end_time=end,
            min_staff=min_v,
            opt_staff=opt,
            max_staff=max_v,
            staff_raw={**{k: (None if pd.isna(v) else str(v)) for k, v in cells.items()},
                       "fixed": fixed},
            meet_place=text("meet_place"),
            work_place=text("work_place"),
            remark_raw=text("remark"),
            # 「2日目」のように日だけを書いた欄は、内容とみなさない
            detail_raw=(d := text("detail")) and (None if set(re.split(r"[、,，]\s*", clean(d))) <= set(days) else d),
            color=read("color", _color),
        )
        tasks += [task.model_copy(update={"day": days.get(d)}) for d in dict.fromkeys(written) or [None]]
    return tasks


def tasks_of(tasks: list[Task], day: str, weather: str, issues: Issues) -> list[Task]:
    """その日・その天気のタスク。日付が空欄のものは、どの日にもあるとみなす。

    同じ業務が2行に登録されていると、必要な人数が2倍になってしまうので、1つにまとめる。
    """
    scope = [t for t in tasks if t.day in (day, None) and weather in t.weather]
    dated = {clean(t.name) for t in scope if t.day}
    out: dict[str, Task] = {}
    for t in scope:
        if not t.day and clean(t.name) in dated:
            issues.note("日付が空欄の業務。同じ名前でこの日の業務があるので使わない", t.name)
            continue
        same = t.model_dump_json(exclude={"task_id", "day", "weather", "color", "detail_raw"})
        if same in out:
            issues.note("同じ内容の業務が2行ある。1つにまとめる", t.name)
            continue
        out[same] = t
    return list(out.values())
