"""CONSTRAINT の宣言を CP-SAT のモデルに変換し、コマごとの配置人数を決める。

変数は count[タスク, コマ, 局] = その局から出す人数。今の type はどれも人数と局だけで
決まるので、同じ局の人を区別しない。区別すると変数が約100倍になり、最適性を証明できない。
誰を入れるかは roster.py で決める。

コマをまたぐ制約もないので、コマごとに別のモデルにして解く。速いうえ、1スレッドで
解けるので、同じ入力なら必ず同じ結果になる(並列に解くと、同点の解のどれが返るか決まらない)。
コマをまたぐ type(休憩・移動・交代など)は、個人を割り当てる段階で扱う。

解き方はコマごとに3段階。
1. 最低人数を割るタスク × コマの数を最小にする
   (hard だが、人が足りない日は守りきれない。守れないときも解を返し、不足を明示する)
2. 1 の件数を増やさずに、足りない人数の合計を最小にする
   (1 だけだと、大人数の業務を0人にして他を満たす解が選ばれやすい)
3. 1 と 2 を保ったまま、soft の点を最大にする

在席一意性(H1)と不在尊重(H2)は、宣言がなくても常に守る。

新しい type を足すには、declarations.PARAMS と COMPILERS に1つずつ登録する。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ortools.sat.python import cp_model

from seeft_eval.context import EvalContext
from seeft_normalize.assignments import STATUS_WORDS
from seeft_normalize.schema import Constraint, IntermediateSchema

SCALE = 1000  # soft の点を整数にする倍率
_Row = dict[str, cp_model.IntVar]  # 局 → 人数


@dataclass
class HeadcountPlan:
    counts: dict[tuple[str, str], dict[str, int]]  # (task_id, slot_id) → 局 → 人数
    shortages: int        # 最低人数を割ったタスク × コマの数
    shortage_bound: int   # これより少なくはできないと証明できた数
    soft_optimal: bool    # 人数の点が最大だと証明できたか
    seconds: float


@dataclass
class _Model:
    """1コマ分のモデル。"""
    slot_id: str
    counts: dict[str, dict[str, cp_model.IntVar]] = field(default_factory=dict)  # タスク → 局
    cp: cp_model.CpModel = field(default_factory=cp_model.CpModel)
    shortages: list[cp_model.IntVar] = field(default_factory=list)
    missing: list[cp_model.IntVar] = field(default_factory=list)  # 最低人数に足りない人数
    rewards: list = field(default_factory=list)  # soft の点(SCALE 倍の整数)
    has_target: set[str] = field(default_factory=set)  # 適性人数が宣言されたタスク

    @classmethod
    def create(cls, sid: str, tasks: list[str], capacity: Counter[str]) -> _Model:
        m = cls(sid)
        for tid in tasks:
            m.counts[tid] = {b: m.cp.new_int_var(0, n, "") for b, n in sorted(capacity.items())}
        for b, n in capacity.items():
            m.cp.add(sum(row[b] for row in m.counts.values()) <= n)
        return m


def _staff_min(c: Constraint, m: _Model, row: _Row) -> None:
    n = c.params["n"]
    if n > 0:
        short = m.cp.new_bool_var("")
        m.cp.add(sum(row.values()) >= n).only_enforce_if(~short)
        m.shortages.append(short)
        missing = m.cp.new_int_var(0, n, "")
        m.cp.add(missing >= n - sum(row.values()))
        m.missing.append(missing)


def _staff_max(c: Constraint, m: _Model, row: _Row) -> None:
    m.cp.add(sum(row.values()) <= c.params["n"])


def _staff_opt(c: Constraint, m: _Model, row: _Row) -> None:
    """評価の S2 と同じ式: 1 − |配置 − 適性| / 適性(0未満は0)。"""
    n = c.params["n"]
    if n == 0:
        return
    m.has_target.add(c.params["task_id"])
    off = m.cp.new_int_var(0, n, "")
    far = m.cp.new_bool_var("")  # ずれが適性人数を超える。点は0のまま
    m.cp.add(off >= n - sum(row.values()))
    m.cp.add(off >= sum(row.values()) - n).only_enforce_if(~far)
    m.cp.add(off == n).only_enforce_if(far)
    m.rewards.append(round(c.weight * SCALE / n) * (n - off))


def _level_fit(c: Constraint, m: _Model, row: _Row) -> None:
    owner = c.params["owner_bureau"]
    others = sum(x for b, x in row.items() if b != owner)
    if c.params["level"] == 3:
        m.cp.add(others == 0)
    else:  # L2: 担当局の人がいなければ、ほかの局の人も置かない
        attended = m.cp.new_bool_var("")
        m.cp.add(sum(x for b, x in row.items() if b == owner) >= attended)
        m.cp.add(others == 0).only_enforce_if(~attended)


# 1つのタスク × コマについて、制約をモデルに加える
COMPILERS: dict[str, Callable[[Constraint, _Model, _Row], None]] = {
    "staff_min": _staff_min,
    "staff_max": _staff_max,
    "staff_opt": _staff_opt,
    "level_fit": _level_fit,
}
# 宣言がなくても常に守るので、モデルに加える処理がない type
ALWAYS_ON = {"uniqueness", "availability"}


def _solve(m: _Model, time_limit: float, seed: int) -> tuple[cp_model.CpSolver, int, int, bool]:
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = seed
    solver.parameters.max_time_in_seconds = time_limit

    def run() -> int:
        status = solver.solve(m.cp)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise RuntimeError(f"{m.slot_id}: 解が見つからない({solver.status_name(status)})")
        return status

    m.cp.minimize(sum(m.shortages))
    run()
    shortages = sum(solver.boolean_value(x) for x in m.shortages)
    bound = round(solver.best_objective_bound)
    m.cp.add(sum(m.shortages) <= shortages)
    m.cp.minimize(sum(m.missing))
    run()
    m.cp.add(sum(m.missing) <= sum(solver.value(x) for x in m.missing))
    # 適性人数の宣言がないタスクには、必要以上に人を置かない
    extra = sum(x for tid, row in m.counts.items() if tid not in m.has_target
                for x in row.values())
    m.cp.maximize(sum(m.rewards) - extra)
    return solver, shortages, bound, run() == cp_model.OPTIMAL


def plan_headcount(schema: IntermediateSchema, constraints: Iterable[Constraint],
                   time_limit: float = 5, seed: int = 0) -> HeadcountPlan:
    """time_limit は1コマ・1段階あたりの秒数。constraints は検証済みのものを渡す。"""
    ctx = EvalContext(schema, [])
    by_task = defaultdict(list)
    for c in constraints:
        if c.type not in ALWAYS_ON:
            by_task[c.params["task_id"]].append(c)
    # 「休憩」などはタスクではなく状態として扱う
    active = {t.task_id: set(ctx.active_slots(t)) for t in schema.tasks
              if t.name not in STATUS_WORDS}

    plan = HeadcountPlan(counts={}, shortages=0, shortage_bound=0, soft_optimal=True, seconds=0)
    for sid in ctx.slots:
        capacity = Counter(p.bureau for p in schema.people
                           if (p.person_id, sid) not in ctx.unavailable)
        m = _Model.create(sid, [tid for tid, slots in active.items() if sid in slots], capacity)
        for tid, row in m.counts.items():
            for c in by_task[tid]:
                COMPILERS[c.type](c, m, row)
        if not m.counts:
            continue
        solver, shortages, bound, optimal = _solve(m, time_limit, seed)
        for tid, row in m.counts.items():
            plan.counts[tid, sid] = {b: n for b, x in row.items() if (n := solver.value(x))}
        plan.shortages += shortages
        plan.shortage_bound += bound
        plan.soft_optimal &= optimal
        plan.seconds += solver.wall_time
    return plan
