"""実データの集計値に似せたダミーのシフトを作る。

先に良いシフトを組み、そこから必要人数と不在を逆算する。
そのため、hard 違反0の手本(schema.assignments)が必ず1つ付く。
名前は「架空 001」の形で、実在の人物とは関係しない。
"""

from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass

from seeft_normalize.schema import (
    Assignment, Availability, IntermediateSchema, Person, Task)
from seeft_normalize.slots import N_SLOTS, _index_to_time, build_slots

DAY = "1日目"
# 44th の局の人数比(名簿 249 名)
BUREAUS = {"企画局": 51, "総務局": 49, "渉外局": 45, "情報局": 45, "制作局": 34, "財務局": 25}
P_ABSENT = 0.09       # 当日不参加(44th は 23/249)
P_PART_TIME = 0.13    # 一部の時間だけ不在(44th の出勤者の 13%)
LONG_TASKS = 7        # 局ごとの常設業務(受付・巡回など)
SHORT_TASKS = 17      # 局ごとの短い業務(準備・片付けなど)
TARGET_LOAD = 21      # 1人の稼働コマ数の目安。44th(中央値 32)より低くし、全員が休憩を取れる手本にする


@dataclass
class _Block:
    task: int
    start: int
    end: int
    owner_only: bool


def _hhmm(i: int) -> str:
    return "24:00" if i == N_SLOTS else _index_to_time(i)


def _people(n: int, rng: random.Random) -> list[Person]:
    total = sum(BUREAUS.values())
    bureaus = [b for b, k in BUREAUS.items() for _ in range(round(n * k / total))]
    bureaus = (bureaus + ["総務局"] * n)[:n]
    people = [Person(person_id=f"P{i:03d}", name=f"架空 {i:03d}", bureau=b)
              for i, b in enumerate(bureaus, start=1)]
    by_bureau = defaultdict(list)
    for p in people:
        by_bureau[p.bureau].append(p)
    for members in by_bureau.values():
        for p, role in zip(rng.sample(members, 3), ("局長", "副局長", "部門長")):
            p.role, p.is_current_lead = [role], True
    rest = [p for p in people if not p.role]
    for p in rng.sample(rest, 5):
        p.is_rest_exempt = True
    return people


def _tasks(people: list[Person], rng: random.Random) -> tuple[list[Task], list[int]]:
    """タスクと、それぞれの席数(同時に入る人数)を作る。"""
    tasks, seats = [], []
    size = defaultdict(int)
    for p in people:
        size[p.bureau] += 1

    def add(owner, start, end, n, level):
        i = len(tasks) + 1
        place = f"会場{rng.randint(1, 30):02d}"
        tasks.append(Task(
            task_id=f"T{i:03d}", name=f"架空業務{i:03d}", owner_bureau=owner, level=level,
            weather=["晴れ"], day=DAY, start_time=_hhmm(start), end_time=_hhmm(end),
            work_place=place, meet_place=place))
        seats.append(n)

    for bureau, n in size.items():
        # 目安の稼働量を、短い業務に約2割、残りを常設業務に配る
        budget = n * (1 - P_ABSENT) * TARGET_LOAD
        for _ in range(SHORT_TASKS):
            length = rng.choice([2, 3, 4, 4, 6])
            start = rng.choice([4, 8, 10, 12, 16, 24, 32, 40, 44, 48, 52, 56])
            k = max(1, round(rng.uniform(0.02, 0.10) * n))
            add(bureau, start, start + length, k, rng.choice([3, 3, 2, 1]))
            budget -= length * k
        shares = [rng.uniform(0.5, 1.5) for _ in range(LONG_TASKS)]
        for share in shares:
            start, end = rng.choice([(8, 48), (10, 44), (12, 48), (16, 44), (8, 56), (14, 60)])
            k = max(2, round(budget * share / sum(shares) / (end - start)))
            add(bureau, start, end, k, rng.choice([3, 3, 2]))
    return tasks, seats


def _blocks(tasks: list[Task], seats: list[int], rng: random.Random) -> list[_Block]:
    """席ごとの担当区間。交代は1コマ被せ、席によって交代時刻をずらす。"""
    out = []
    for i, (t, k) in enumerate(zip(tasks, seats)):
        start, end = (_slot(t.start_time), _slot(t.end_time))
        for seat in range(k):
            owner_only = t.level != 1 and (t.level == 3 or seat == 0)
            if end - start <= 8:
                out.append(_Block(i, start, end, owner_only))
                continue
            at, first = start, True
            while at < end:
                length = rng.randint(4, 8) if first else rng.randint(7, 9)
                stop = min(end, at + length)
                if end - stop < 4:
                    stop = end
                out.append(_Block(i, at, stop, owner_only))
                at, first = (stop - 1 if stop < end else end), False
    return sorted(out, key=lambda b: (b.start, not b.owner_only, rng.random()))


def _slot(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return (h * 60 + m - 360) // 15


def generate(seed: int, n_people: int = 300) -> IntermediateSchema:
    rng = random.Random(seed)
    people = _people(n_people, rng)
    tasks, seats = _tasks(people, rng)

    away: dict[str, set[int]] = {}
    for p in people:
        r = rng.random()
        if r < P_ABSENT and not p.role:
            away[p.person_id] = set(range(N_SLOTS))
        elif r < P_ABSENT + P_PART_TIME:
            length = rng.randint(8, 40)
            start = rng.randint(8, 56 - min(length, 40))
            away[p.person_id] = set(range(start, min(N_SLOTS, start + length)))
        else:
            away[p.person_id] = set()

    work: dict[str, dict[int, int]] = {p.person_id: {} for p in people}
    last_end = {p.person_id: -99 for p in people}
    workers = [p for p in people if len(away[p.person_id]) < N_SLOTS]
    for b in _blocks(tasks, seats, rng):
        t = tasks[b.task]
        span = set(range(b.start, b.end))
        free = [p for p in workers
                if (p.bureau == t.owner_bureau or not b.owner_only)
                and last_end[p.person_id] < b.start and not span & away[p.person_id]]
        if not free:
            continue  # 埋まらない席は、あとで最低人数に反映する
        def cost(p):
            # 1時間の休憩を挟めて、自局で、出られる時間に対して負担の軽い人を選ぶ
            load = len(work[p.person_id]) / (N_SLOTS - len(away[p.person_id]))
            rested = b.start - last_end[p.person_id] >= 4
            return (not rested, p.bureau != t.owner_bureau, round(load, 1), rng.random())
        pid = min(free, key=cost).person_id
        for s in span:
            work[pid][s] = b.task
        last_end[pid] = b.end

    count = defaultdict(int)
    for day in work.values():
        for s, i in day.items():
            count[i, s] += 1
    for i, (t, k) in enumerate(zip(tasks, seats)):
        actual = [count[i, s] for s in range(_slot(t.start_time), _slot(t.end_time))]
        t.opt_staff = sorted(actual)[len(actual) // 2] or 1
        # 余裕を持たせ、人数を多少動かしても hard 違反にならないようにする
        t.min_staff = min(max(1, int(t.opt_staff * 0.6)), min(actual))
        t.max_staff = max(t.opt_staff + max(1, round(t.opt_staff * 0.4)), max(actual))
        bureau = {p.person_id: p.bureau for p in people}
        for s in range(_slot(t.start_time), _slot(t.end_time)):
            crew = [bureau[pid] for pid, day in work.items() if day.get(s) == i]
            if crew and t.owner_bureau not in crew:
                t.level = 1  # 自局の人を置けなかった業務は、誰でもできる業務とみなす

    slots = build_slots(DAY)
    assignments = []
    for p in people:
        pid = p.person_id
        for s, status, task in _day_cells(work[pid], away[pid]):
            assignments.append(Assignment(
                person_id=pid, slot_id=slots[s].slot_id, status=status,
                task_id=None if task is None else tasks[task].task_id))
    return IntermediateSchema(
        people=people, tasks=tasks, slots=slots, assignments=assignments,
        availability=[Availability(person_id=p.person_id, slot_id=s.slot_id,
                                   available=s.index not in away[p.person_id],
                                   reason="架空の予定" if s.index in away[p.person_id] else None)
                      for p in people for s in slots],
        meta={"source": "synthetic", "seed": seed, "scope": {"day": DAY, "weather": "晴れ"}})


def _day_cells(work: dict[int, int], away: set[int]):
    """1日分のセル。仕事の間の4コマ以上の空きを、前から順に休憩にする(目安は計8コマ)。"""
    rest: set[int] = set()
    if work:
        s = min(work)
        while s < max(work) and len(rest) < 8:
            e = s
            while e not in work and e not in away and e < max(work):
                e += 1
            if e - s >= 4:
                rest |= set(range(s, s + (e - s) // 4 * 4))
            s = max(e, s + 1)
    for s in range(N_SLOTS):
        if s in work:
            yield s, "assigned", work[s]
        elif s in away:
            yield s, "unavailable", None
        else:
            yield s, "break" if s in rest else "unassigned", None
