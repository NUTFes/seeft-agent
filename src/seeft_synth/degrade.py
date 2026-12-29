"""良いシフトに、種類と強さを決めて欠陥を入れる。

どの欠陥も、影響を与える対象(人・業務)の割合 level(0–1)で強さを表す。
対象は乱数の並び順で選ぶので、同じ seed なら、強い level は弱い level の対象を必ず含む。
仕事を移すときは同じ局の出勤可能な人に限り、hard 違反をなるべく増やさない。
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable

from seeft_normalize.schema import AssignStatus, Assignment, IntermediateSchema

ASSIGNED, BREAK, FREE = (
    AssignStatus.assigned, AssignStatus.break_, AssignStatus.unassigned)
Cell = tuple[AssignStatus, str | None]
IDLE: Cell = (FREE, None)


class Board:
    """編集できるシフト表。grid[person_id][コマ番号] = (status, task_id)"""

    def __init__(self, schema: IntermediateSchema, assignments: list[Assignment] | None = None):
        self.schema = schema
        self.slots = [s.slot_id for s in sorted(schema.slots, key=lambda s: s.index)]
        index = {sid: i for i, sid in enumerate(self.slots)}
        self.grid = {p.person_id: [IDLE] * len(self.slots) for p in schema.people}
        for a in schema.assignments if assignments is None else assignments:
            self.grid[a.person_id][index[a.slot_id]] = (a.status, a.task_id)
        self.away = {(a.person_id, index[a.slot_id])
                     for a in schema.availability if not a.available}
        self.bureau = {p.person_id: p.bureau for p in schema.people}
        self.tasks = {t.task_id: t for t in schema.tasks}
        self.workers = [p for p, day in self.grid.items() if any(c[0] == ASSIGNED for c in day)]
        self.by_bureau = defaultdict(list)
        for p in self.workers:
            self.by_bureau[self.bureau[p]].append(p)

    def assignments(self) -> list[Assignment]:
        # 値は検証済みのものだけなので、検証を省いて速くする
        return [Assignment.model_construct(person_id=p, slot_id=self.slots[i], status=s, task_id=t)
                for p, day in self.grid.items() for i, (s, t) in enumerate(day)]

    def works(self, p: str, i: int) -> bool:
        return self.grid[p][i][0] == ASSIGNED

    def can_take(self, p: str, i: int) -> bool:
        return not self.works(p, i) and (p, i) not in self.away \
            and self.grid[p][i][0] != AssignStatus.unavailable

    def is_idle(self, p: str, i: int) -> bool:
        """空いていて、出勤もできる(休憩は含まない)。"""
        return self.grid[p][i] == IDLE and (p, i) not in self.away

    def give(self, src: str, dst: str, i: int) -> None:
        """src の i コマ目の仕事を dst に移す。人数は変わらない。"""
        self.grid[dst][i], self.grid[src][i] = self.grid[src][i], IDLE

    def runs(self, p: str) -> list[tuple[int, int, Cell]]:
        """同じセルが続く区間 [start, end) の一覧。"""
        out, day, a = [], self.grid[p], 0
        for i in range(1, len(day) + 1):
            if i == len(day) or day[i] != day[a]:
                out.append((a, i, day[a]))
                a = i
        return out

    def take_over(self, dst: str, slots: list[int], donors: list[str]) -> None:
        """dst が slots の間、できるだけ少ない相手から仕事を引き継いで働く。"""
        left = [i for i in slots if self.can_take(dst, i)]
        while left:
            best = max(donors, key=lambda d: sum(self.works(d, i) for i in left), default=None)
            got = [i for i in left if best and best != dst and self.works(best, i)]
            if not got:
                return
            for i in got:
                self.give(best, dst, i)
            left = [i for i in left if i not in got]


def _pick(items: list, level: float, rng: random.Random) -> list:
    items = sorted(items)
    rng.shuffle(items)
    return items[:round(len(items) * level)]


def _donors(b: Board, p: str, protected: set[str]) -> list[str]:
    return [d for d in b.by_bureau[b.bureau[p]] if d != p and d not in protected]


def overbind(b: Board, level: float, rng: random.Random) -> None:
    """S1: 選ばれた人の、出られる時間の8割以上を仕事で埋める。"""
    chosen = _pick(b.workers, level * 0.4, rng)  # 残りの人から仕事を集めるので、最大でも4割
    for p in chosen:
        free = [i for i in range(len(b.slots)) if (p, i) not in b.away]
        b.take_over(p, free, _donors(b, p, set(chosen)))


def misstaff(b: Board, level: float, rng: random.Random) -> None:
    """S2: 選ばれた業務の人数を、許容範囲の下限か上限まで動かす。"""
    for tid in _pick(list(b.tasks), level, rng):
        t, under = b.tasks[tid], rng.random() < 0.5
        for i in range(len(b.slots)):
            crew = [p for p in b.workers if b.grid[p][i] == (ASSIGNED, tid)]
            if not crew:
                continue
            crew.sort(key=lambda p: b.bureau[p] != t.owner_bureau)  # 自局の人を残す(H5)
            if under and t.min_staff is not None:
                for p in crew[max(1, t.min_staff):]:
                    b.grid[p][i] = IDLE
            elif not under and t.max_staff is not None:
                spare = [p for p in b.by_bureau[t.owner_bureau] if b.is_idle(p, i)]
                for p in spare[:max(0, t.max_staff - len(crew))]:
                    b.grid[p][i] = (ASSIGNED, tid)


def lose_breaks(b: Board, level: float, rng: random.Random) -> None:
    """S3: 選ばれた人の休憩を、ほかの人の仕事で埋める。"""
    chosen = _pick(b.workers, level * 0.6, rng)
    for p in chosen:
        rest = [i for i, c in enumerate(b.grid[p]) if c[0] == BREAK]
        b.take_over(p, rest, _donors(b, p, set(chosen)))
        for i in rest:
            if b.grid[p][i][0] == BREAK:
                b.grid[p][i] = IDLE


def no_travel(b: Board, level: float, rng: random.Random) -> None:
    """S4: 選ばれた人を、勤務の途中で別の場所の人と移動時間なしに入れ替える。"""
    for p in _pick(b.workers, level, rng):
        for start, end, cell in b.runs(p):
            if cell[0] != ASSIGNED or end - start < 4 or cell[1] not in b.tasks:
                continue
            c, place = (start + end) // 2, b.tasks[cell[1]].work_place
            for q in b.by_bureau[b.bureau[p]]:
                other = b.grid[q][c]
                if other[0] != ASSIGNED or b.grid[q][c - 1] != other or other[1] not in b.tasks \
                        or b.tasks[other[1]].work_place in (place, None):
                    continue
                for i in range(c, end):
                    if b.grid[p][i] != cell or b.grid[q][i] != other:
                        break
                    b.grid[p][i], b.grid[q][i] = other, cell
                break


def no_overlap(b: Board, level: float, rng: random.Random) -> None:
    """S5: 選ばれた業務で、交代のたびに全員を一斉に入れ替える。"""
    for tid in _pick(list(b.tasks), level, rng):
        cell, owner = (ASSIGNED, tid), b.tasks[tid].owner_bureau
        crew = lambda i: {p for p in b.workers if b.grid[p][i] == cell}
        for i in range(1, len(b.slots)):
            before, after = crew(i - 1), crew(i)
            if not before - after or not before & after:
                continue
            for p in sorted(before & after):
                end = i
                while end < len(b.slots) and b.grid[p][end] == cell:
                    end += 1
                fresh = [q for q in b.by_bureau[owner] if q not in before
                         and all(b.is_idle(q, j) for j in range(i, end))]
                if fresh:
                    q = rng.choice(fresh)
                    for j in range(i, end):
                        b.give(p, q, j)


def concentrate(b: Board, level: float, rng: random.Random) -> None:
    """S6: 選ばれた人の仕事を、区間ごと、同じ局の忙しい人へ移す。"""
    chosen = set(_pick(b.workers, level * 0.5, rng))
    load = {p: sum(c[0] == ASSIGNED for c in b.grid[p]) for p in b.workers}
    for p in sorted(chosen):
        blocks = [r for r in b.runs(p) if r[2][0] == ASSIGNED]
        for start, end, _ in blocks:
            able = [q for q in _donors(b, p, chosen)
                    if all(b.is_idle(q, i) for i in range(start, end))]
            if able:
                q = max(able, key=lambda x: (load[x], x))  # 忙しい人にさらに積む
                for i in range(start, end):
                    b.give(p, q, i)
                load[q] += end - start


def long_runs(b: Board, level: float, rng: random.Random) -> None:
    """S7: 選ばれた人を5時間以上続けて働かせる。"""
    chosen = _pick(b.workers, level * 0.5, rng)
    for p in chosen:
        work = [i for i, c in enumerate(b.grid[p]) if c[0] == ASSIGNED]
        if not work:  # 先に入れた別の欠陥で、仕事がなくなった人
            continue
        start = work[0]
        b.take_over(p, list(range(start, min(len(b.slots), start + 22))),
                    _donors(b, p, set(chosen)))


def uneven_breaks(b: Board, level: float, rng: random.Random) -> None:
    """S8: 選ばれた人の休憩を取り上げ、ほかの人の空きを休憩にする。仕事は動かさない。"""
    chosen = _pick(b.workers, level * 0.6, rng)
    for p in chosen:
        lost = [i for i, c in enumerate(b.grid[p]) if c[0] == BREAK]
        for i in lost:
            b.grid[p][i] = IDLE
        q = rng.choice(_donors(b, p, set(chosen)) or [p])
        spare = [i for i, c in enumerate(b.grid[q]) if c == IDLE and (q, i) not in b.away]
        for i in spare[:len(lost)]:
            b.grid[q][i] = (BREAK, None)


def chop(b: Board, level: float, rng: random.Random) -> None:
    """S9: 選ばれた人の仕事を、同じ局の別の仕事の人と15分おきに入れ替える。"""
    for p in _pick(b.workers, level, rng):
        for start, end, cell in b.runs(p):
            if cell[0] != ASSIGNED or end - start < 4:
                continue
            for q in b.by_bureau[b.bureau[p]]:
                other = b.grid[q][start:end]
                if other[0][0] == ASSIGNED and other[0] != cell and len(set(other)) == 1:
                    for i in range(start + 1, end, 2):
                        b.grid[p][i], b.grid[q][i] = b.grid[q][i], b.grid[p][i]
                    break


# 欠陥 → (おもに対応する項目, 処理)
DEFECTS: dict[str, tuple[str, Callable[[Board, float, random.Random], None]]] = {
    "overbind": ("wish", overbind),
    "misstaff": ("staff_opt", misstaff),
    "lose_breaks": ("break", lose_breaks),
    "no_travel": ("warp", no_travel),
    "no_overlap": ("handover", no_overlap),
    "concentrate": ("load_balance", concentrate),
    "long_runs": ("fatigue", long_runs),
    "uneven_breaks": ("break_fairness", uneven_breaks),
    "chop": ("stint", chop),
}


def shuffle_cells(b: Board, level: float, rng: random.Random) -> None:
    """抜け道の点検用: 選ばれたコマで、担当者を無作為に入れ替える。"""
    for i in _pick(list(range(len(b.slots))), level, rng):
        cells = [b.grid[p][i] for p in b.workers]
        rng.shuffle(cells)
        for p, c in zip(b.workers, cells):
            b.grid[p][i] = c


def drop_people(b: Board, level: float, rng: random.Random) -> None:
    """抜け道の点検用: 選ばれた人の仕事をすべて外す。"""
    for p in _pick(b.workers, level, rng):
        b.grid[p] = [IDLE if c[0] == ASSIGNED else c for c in b.grid[p]]


LOOPHOLES = {"shuffle_cells": shuffle_cells, "drop_people": drop_people}


def degrade(schema: IntermediateSchema, levels: dict[str, float], seed: int,
            assignments: list[Assignment] | None = None) -> list[Assignment]:
    """欠陥を決まった順に入れたシフトを返す。元の schema は変えない。"""
    board = Board(schema, assignments)
    for name, apply in {**{k: f for k, (_, f) in DEFECTS.items()}, **LOOPHOLES}.items():
        if levels.get(name):
            apply(board, levels[name], random.Random(f"{seed}:{name}"))
    return board.assignments()
