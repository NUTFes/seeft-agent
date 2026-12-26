"""Soft スコア(S1–S9)。SCORING.md §3.2・§4.2 準拠。

各項目の充足度を 0–1 で出し、重みを掛けて合計する(満点100)。
対象が1件もない項目の充足度は、人を対象とするもの(S1・S3・S6・S7・S8・S9)は 0、
切り替えや交代を対象とするもの(S4・S5)と S2 は 1 とする。
空のシフト表が、休憩や負担の項目で高得点になるのを防ぐため。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from itertools import groupby, pairwise

import pandas as pd
from pydantic import BaseModel

from seeft_normalize.schema import (
    AssignStatus, Assignment, Constraint, Hardness, IntermediateSchema, Person, Task)

from .config import ScoringConfig, load_config
from .context import EvalContext

EXECUTIVE_ROLES = {"委員長", "副委員長", "局長", "副局長"}  # 部門長は休憩を取る前提
REST_SLOTS = 4  # 休んだとみなす最短の長さ(1時間)
_MOVABLE = {AssignStatus.break_, AssignStatus.standby, AssignStatus.unassigned}


class SoftItem(BaseModel):
    constraint_id: str
    type: str
    weight: float
    satisfaction: float  # 0–1
    points: float        # weight × satisfaction
    n: int               # 評価した対象の数(人・コマ・切り替えなど)


class SoftScoreResult(BaseModel):
    score: float  # 0–100
    items: list[SoftItem]
    config_hash: str


def gini(values: list[int]) -> float:
    """ジニ係数。0 = 完全に均等。"""
    total, n = sum(values), len(values)
    if total == 0:
        return 0.0
    ranked = sum(i * v for i, v in enumerate(sorted(values), start=1))
    return 2 * ranked / (n * total) - (n + 1) / n


def _mean(values: list[float], default: float) -> tuple[float, int]:
    return (sum(values) / len(values) if values else default), len(values)


def _runs(day: list[AssignStatus], status: AssignStatus) -> list[int]:
    """status が連続する区間の長さ。"""
    return [len(list(g)) for s, g in groupby(day) if s == status]


def rest_pattern(day: list[AssignStatus]) -> tuple[list[int], list[int]]:
    """1日を(ひと続きの稼働コマ数, 数えてよい休憩のコマ数)に分ける。

    - 稼働は、1時間以上の休みか不在を挟むまで続いているとみなす。15分の移動は休みではない
    - 休憩は、それまでに合計1時間以上働いていて、後にも仕事があるものだけを数える。
      後の仕事の長さは問わない(午後に休み、夜に30分だけ片付けに入る人は休めている)
    """
    def kind(s: AssignStatus) -> str:
        return ("work" if s == AssignStatus.assigned
                else "away" if s == AssignStatus.unavailable else "rest")

    stretches: list[int] = [0]
    breaks: list[int] = []
    waiting: list[int] = []  # 後に仕事があれば数える休憩
    for k, g in groupby(day, key=kind):
        cells = list(g)
        if k == "work":
            stretches[-1] += len(cells)
            breaks += waiting
            waiting = []
        elif k == "away" or len(cells) >= REST_SLOTS:
            if k == "rest" and sum(stretches) >= REST_SLOTS:
                waiting += _runs(cells, AssignStatus.break_)
            stretches.append(0)
    return [n for n in stretches if n], breaks


def is_rest_exempt(p: Person) -> bool:
    """執行部・元執行部は立場上休憩を取らないため、休憩の評価から除く。"""
    return p.is_rest_exempt or p.is_alumni_lead or bool(EXECUTIVE_ROLES & set(p.role))


def _break_targets(ctx: EvalContext) -> list[str]:
    return [pid for pid in ctx.workers if not is_rest_exempt(ctx.people[pid])]


def _wish(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S1: 出勤可能コマが仕事で埋まりすぎていないか。

    希望データには出勤の可否しかないため、過剰な拘束の少なさで測る。
    埋まっている割合が max_load_ratio 以下なら1、全コマ埋まると0。
    不在コマへの割り当ては H2 で数えるので、ここには含めない。
    """
    limit = params["max_load_ratio"]
    scores = []
    for pid in ctx.workers:
        free = [sid for sid in ctx.slots if (pid, sid) not in ctx.unavailable]
        used = sum((pid, sid) in ctx.tasks_by_cell for sid in free)
        ratio = used / len(free) if free else 1.0
        scores.append(min(1.0, (1 - ratio) / (1 - limit)))
    return _mean(scores, 0.0)


def _staff_opt(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S2: タスク × 稼働コマごとに、配置人数が適性人数に近いほど高い。"""
    scores = []
    for t in ctx.tasks.values():
        if not t.opt_staff or t.name in ctx.status_words:
            continue
        for sid in ctx.active_slots(t):
            n = len(ctx.members.get((t.task_id, sid), ()))
            scores.append(max(0.0, 1 - abs(n - t.opt_staff) / t.opt_staff))
    return _mean(scores, 1.0)


def _break(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S3: 1時間の休憩を規定回数取れた人の割合。稼働コマ数で重み付けする。"""
    got = total = 0
    targets = _break_targets(ctx)
    for pid in targets:
        day = ctx.day(pid)
        load = day.count(AssignStatus.assigned)
        blocks = sum(n // params["block_len_slots"] for n in rest_pattern(day)[1])
        total += load
        got += load if blocks >= params["min_blocks"] else 0
    return (got / total if total else 0.0), len(targets)


def _break_fairness(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S8: 休憩が平局員に均等に配られ、極端に少ない人がいないか。"""
    slots = [sum(rest_pattern(ctx.day(pid))[1]) for pid in _break_targets(ctx)]
    if not sum(slots):  # 全員0コマは「均等」だが、休憩を配っていないので0とする
        return 0.0, len(slots)
    low = float(pd.Series(slots).quantile(params["low_pct"] / 100))
    floor = min(1.0, low / params["target_slots"])
    return (params["gini_weight"] * (1 - gini(slots)) + params["floor_weight"] * floor,
            len(slots))


def move_rule(params: dict) -> Callable[[Task, Task], bool]:
    """2つのタスクを続けて行うとき、間に移動コマが要るかを判定する関数を返す。

    場所は作業場所、なければ集合場所で見る。
    """
    clusters = [set(places) for places in params["near_places"].values()]
    keywords = [k.casefold() for k in params["event_keywords"]]

    def is_event(t: Task) -> bool:
        return any(k in t.name.casefold() for k in keywords)

    def needs_move(a: Task, b: Task) -> bool:
        pa, pb = a.work_place or a.meet_place, b.work_place or b.meet_place
        if not pa or not pb or pa == pb or {pa, pb} & set(params["unspecific_places"]):
            return False
        if any({pa, pb} <= c for c in clusters):
            return False
        return not (params["exempt_same_bureau_event"] and a.owner_bureau is not None
                    and a.owner_bureau == b.owner_bureau and is_event(a) and is_event(b))

    return needs_move


def _warp(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S4: 場所が変わるタスク切り替えのうち、移動コマを確保した割合。"""
    needs_move = move_rule(params)
    scores = []
    for pid in ctx.workers:
        prev, gap = None, 0
        for sid, status in zip(ctx.slots, ctx.day(pid)):
            if status != AssignStatus.assigned:
                gap += status in _MOVABLE
                continue
            # 二重割り当て(H1違反)のコマは、代表として ID が最小のタスクで見る
            task = ctx.tasks.get(min(ctx.tasks_by_cell[pid, sid]))
            if prev and task and prev.task_id != task.task_id and needs_move(prev, task):
                scores.append(float(gap >= params["move_slots"]))
            prev, gap = task, 0  # 対象外のタスクは場所が分からないので、前後の判定を切る
    return _mean(scores, 1.0)


def _handover(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S5: 稼働中に誰かが抜けるとき、前のコマからいる人が残っているか。

    1コマ被せて交代すれば残る。一斉に入れ替わるか、無人になると残らない。
    """
    scores = []
    for t in ctx.tasks.values():
        for a, b in pairwise(ctx.active_slots(t)):
            before = ctx.members.get((t.task_id, a), set())
            after = ctx.members.get((t.task_id, b), set())
            if before - after:
                scores.append(float(bool(before & after)))
    return _mean(scores, 1.0)


def _load_balance(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S6: 出勤者の稼働コマ数の均等さ(1 − ジニ係数)。"""
    loads = [ctx.day(pid).count(AssignStatus.assigned) for pid in ctx.workers]
    return (1 - gini(loads) if loads else 0.0), len(loads)


def _fatigue(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S7: 休みなしに働く時間の長さ。上限までは1、超えると over_limit_score に落ち、
    そこから zero_at_slots で0になるまで下がる。人ごとの平均。"""
    return _mean([max(0.0, 1 - strain(max(rest_pattern(ctx.day(pid))[0]), params))
                  for pid in ctx.workers], 0.0)


def strain(longest: int, params: dict) -> float:
    """S7 の減点の割合。zero_at_slots を超えると1より大きくなる。"""
    limit, over = params["max_consecutive_slots"], params["over_limit_score"]
    if longest <= limit:
        return 0.0
    return 1 - over + over * (longest - limit) / (params["zero_at_slots"] - limit)


def stint_goal(task: Task, active: int, params: dict) -> int:
    """1回に続けてほしいコマ数。active は業務の稼働コマ数。0なら細切れを判定しない。"""
    if any(k in task.name for k in params["exempt_keywords"]):
        return 0
    return min(params["min_slots"], active)


def _stint(ctx: EvalContext, params: dict) -> tuple[float, int]:
    """S9: 1つの仕事を続けた長さが、目安(1時間)に届いているか。仕事1回ごとの平均。"""
    goals = {t.task_id: stint_goal(t, len(ctx.active_slots(t)), params)
             for t in ctx.tasks.values()}
    scores = []
    for pid in ctx.workers:
        # 二重割り当て(H1違反)のコマは、代表として ID が最小のタスクで見る
        row = (min(ctx.tasks_by_cell.get((pid, sid), [""])) for sid in ctx.slots)
        for tid, g in groupby(row):
            if goal := goals.get(tid):  # 対象外のタスクは、本来の長さが分からない
                scores.append(min(1.0, len(list(g)) / goal))
    return _mean(scores, 0.0)


# type → (ID, 採点関数)
SCORERS: dict[str, tuple[str, Callable[[EvalContext, dict], tuple[float, int]]]] = {
    "wish": ("S1", _wish),
    "staff_opt": ("S2", _staff_opt),
    "break": ("S3", _break),
    "warp": ("S4", _warp),
    "handover": ("S5", _handover),
    "load_balance": ("S6", _load_balance),
    "fatigue": ("S7", _fatigue),
    "break_fairness": ("S8", _break_fairness),
    "stint": ("S9", _stint),
}


def build_soft_constraints(config: ScoringConfig) -> list[Constraint]:
    params = config.model_dump(by_alias=True, exclude={"weights"})
    return [Constraint(constraint_id=cid, type=type_, hardness=Hardness.soft,
                       weight=config.weights[type_], params=params.get(type_, {}))
            for type_, (cid, _) in SCORERS.items()]


def run_soft_scores(schema: IntermediateSchema, assignments: Iterable[Assignment],
                    config: ScoringConfig | None = None) -> SoftScoreResult:
    """assignments を採点する。schema.assignments(参照シフト)は使わない。"""
    config = config or load_config()
    ctx = EvalContext(schema, assignments)
    items = []
    for c in build_soft_constraints(config):
        satisfaction, n = SCORERS[c.type][1](ctx, c.params)
        items.append(SoftItem(constraint_id=c.constraint_id, type=c.type, weight=c.weight,
                              satisfaction=satisfaction, points=c.weight * satisfaction, n=n))
    return SoftScoreResult(score=sum(i.points for i in items), items=items,
                           config_hash=config.hash)
