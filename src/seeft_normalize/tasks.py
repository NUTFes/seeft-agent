"""TASK 正規化: 全タスクCSV → Task[]。

DESIGN.md「正規化ルール / TASK」「人数列(min/opt/max)の数値化」準拠。
- 開始/終了時間: HH:MM ゼロ埋め(6:00→06:00)。空は None
- レベル: レベルN→int(N)。空は None
- 天気: 絵文字除去→[晴れ,雨] 配列(順序揺れ吸収)
- 日付: そのまま enum 値文字列
- 管轄局: 執行部/実行委員 は is_cross_bureau=True
- 人数: Maximum/気合い/全員 を「局→動員可能人数」辞書で解決
"""

from __future__ import annotations

import re

import pandas as pd

from .schema import Task

_LEVEL_RE = re.compile(r"レベル\s*(\d+)")
_WEATHER_TOKENS = ["晴れ", "雨"]


def build_capacity_dict(people) -> dict[str, int]:
    """名簿の Person[] から「局→動員可能人数」辞書を自動算出。

    DESIGN.md: 名簿からの自動算出をデフォルトとし運用で上書き可能。
    """
    cap: dict[str, int] = {}
    for p in people:
        cap[p.bureau] = cap.get(p.bureau, 0) + 1
    cap["_ALL_"] = sum(cap.values())  # 実行委員全体
    return cap


def _zero_pad_time(v) -> str | None:
    if v is None or pd.isna(v):
        return None
    s = str(v).strip()
    if not s or ":" not in s:
        return None
    h, m = s.split(":")
    return f"{int(h):02d}:{int(m):02d}"


def _level(v) -> int | None:
    if v is None or pd.isna(v):
        return None
    m = _LEVEL_RE.search(str(v))
    return int(m.group(1)) if m else None


def _weather(v) -> list[str]:
    if v is None or pd.isna(v):
        return ["晴れ", "雨"]  # 空は両対応
    s = str(v)
    out = [w for w in _WEATHER_TOKENS if w in s]
    # 元データの順序ではなく [晴れ,雨] の正準順に揃える
    return out or ["晴れ", "雨"]


def _resolve_staff(raw, role: str, owner_bureau, cap: dict[str, int],
                   opt_fallback=None, explicit_max=None):
    """人数1セルを int へ解決。role は 'min'/'opt'/'max'。

    Maximum: 総動員系。局横断で人を借りる運用があり、明示値が局人数を
    超えるケースがあるため、上限は max(管轄局人数, 明示min/opt) とする
    (min<=opt<=max の不変条件を壊さないため)。explicit_max に同一タスクの
    明示数値の最大を渡す。
    """
    if raw is None or pd.isna(raw):
        return None
    s = str(raw).strip()
    if re.fullmatch(r"\d+", s):
        return int(s)
    low = s.lower()
    bureau_cap = cap.get(owner_bureau, cap.get("_ALL_", 0))
    if low == "maximum":  # 総動員系
        upper = max(bureau_cap, explicit_max or 0)
        if role == "max":
            return upper
        if role == "min":
            return opt_fallback if opt_fallback is not None else upper
        return upper  # opt
    if s == "気合い":  # 財務局: 人数制約なし
        if role == "min":
            return opt_fallback or 1
        if role == "max":
            return bureau_cap  # 実装上は局人数を上限とする
        return opt_fallback
    if s == "全員":  # 全体集合: min=opt=max=母集団
        return bureau_cap
    return None  # 未知の非数値


def normalize_tasks(tasks_csv: str, people) -> list[Task]:
    cap = build_capacity_dict(people)
    df = pd.read_csv(tasks_csv, skiprows=1, dtype=str)
    df = df[df["シフト名"].notna()].reset_index(drop=True)

    tasks: list[Task] = []
    for i, row in df.iterrows():
        owner = (str(row["管轄局"]).strip() if pd.notna(row.get("管轄局")) else None)
        # 同一タスク内の明示数値(min/opt)の最大。Maximum解決の下限保証に使う
        explicit_vals = []
        for c in ("最低人数", "適性人数", "最大人数"):
            v = row.get(c)
            if pd.notna(v) and re.fullmatch(r"\d+", str(v).strip()):
                explicit_vals.append(int(str(v).strip()))
        explicit_max = max(explicit_vals) if explicit_vals else 0

        opt_v = row.get("適性人数")
        opt = _resolve_staff(opt_v, "opt", owner, cap, explicit_max=explicit_max)
        min_v = _resolve_staff(row.get("最低人数"), "min", owner, cap,
                               opt_fallback=opt, explicit_max=explicit_max)
        max_v = _resolve_staff(row.get("最大人数"), "max", owner, cap,
                               opt_fallback=opt, explicit_max=explicit_max)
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

        task = Task(
            task_id=f"T{i + 1:03d}",
            name=str(row["シフト名"]).strip(),
            owner_bureau=owner,
            is_cross_bureau=(owner in {"執行部", "実行委員"}),
            level=_level(row.get("レベル")),
            weather=_weather(row.get("天気")),
            day=(str(row["日付"]).strip() if pd.notna(row.get("日付")) else None),
            start_time=_zero_pad_time(row.get("開始時間")),
            end_time=_zero_pad_time(row.get("終了時間")),
            min_staff=min_v,
            opt_staff=opt,
            max_staff=max_v,
            staff_raw={
                "min": (None if pd.isna(row.get("最低人数")) else str(row.get("最低人数"))),
                "opt": (None if pd.isna(opt_v) else str(opt_v)),
                "max": (None if pd.isna(row.get("最大人数")) else str(row.get("最大人数"))),
                "fixed": fixed,
            },
            meet_place=(str(row["集合場所"]).strip() if pd.notna(row.get("集合場所")) else None),
            work_place=(str(row["作業場所"]).strip() if pd.notna(row.get("作業場所")) else None),
            remark_raw=(str(row["備考"]).strip() if pd.notna(row.get("備考")) else None),
        )
        tasks.append(task)
    return tasks
