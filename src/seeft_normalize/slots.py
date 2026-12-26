"""SLOT 生成: 6:00–23:45 / 15分刻み / 72コマ固定。

DESIGN.md「SLOTを独立エンティティ化」準拠。index(0–71)を全レイヤーで共有する。
day を指定して、その日の72スロットを生成する。
"""

from __future__ import annotations

from .schema import Slot

START_HOUR = 6
N_SLOTS = 72  # 6:00 .. 23:45


def _index_to_time(index: int) -> str:
    total_min = (START_HOUR * 60) + index * 15
    return f"{total_min // 60:02d}:{total_min % 60:02d}"


def time_to_index(hhmm: str) -> int:
    """HH:MM → index(0–71)。範囲外は ValueError。"""
    h, m = map(int, hhmm.split(":"))
    idx = ((h * 60 + m) - START_HOUR * 60) // 15
    if not (0 <= idx < N_SLOTS):
        raise ValueError(f"time {hhmm} out of slot range")
    return idx


def build_slots(day: str) -> list[Slot]:
    return [
        Slot(slot_id=f"{day}_{i:02d}", day=day, index=i, time=_index_to_time(i))
        for i in range(N_SLOTS)
    ]


# 列ヘッダ(6:00..23:45)→index の対応。シフト/希望CSVの列解釈に使う。
TIME_TO_INDEX = {_index_to_time(i): i for i in range(N_SLOTS)}
