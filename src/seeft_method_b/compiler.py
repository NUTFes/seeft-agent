"""CONSTRAINT の宣言を CP-SAT のモデルに変換し、コマごとの配置人数を決める。

変数は count[タスク, コマ, 局] = その局から出す人数。person のほかの type は人数と局だけで
決まるので、同じ局の人を区別しない。区別すると変数が約100倍になり、最適性を証明できない。
誰を入れるかは roster.py で決める。
person の決まりがある人だけは、1人ずつ区別する。member の決まりは、条件に当てはまるかどうかで
局の人をさらに分ける(people.py)。

コマをまたぐ制約は食事だけなので、食事の時間帯は1つに、ほかはコマごとに別のモデルにして解く。
速いうえ、1スレッドで解けるので、同じ入力なら必ず同じ結果になる
(並列に解くと、同点の解のどれが返るか決まらない)。
コマをまたぐ type(休憩・移動・交代など)は、個人を割り当てる段階(roster.py)で扱う。

解き方は4段階。
1. 人が大きく足りないタスク × コマの数を最小にする。最低人数の半分に届かない数、8割に届かない数の順(ROUGH)
   (2 だけだと、件数を減らすために、大人数の業務1つに不足が集まる。46人の業務が14人になった例がある)
2. 最低人数を割るタスク × コマの数を最小にする
   (hard だが、人が足りない日は守りきれない。守れないときも解を返し、不足を明示する)
3. 足りない人数の合計を最小にする
4. ここまでを保ったまま、soft の点を最大にする
person・member の決まりがあれば、1 の前に、守れない数を最小にする。人数より優先する。
両方は守れないときは、名前を挙げた person を優先する。
member の人数に足りない分は、3 に含める。
「できれば」のものは、3 の後に最小にする。

在席一意性(H1)と不在尊重(H2)は、宣言がなくても常に守る。

人数に関わる type を足すには、declarations.PARAMS と COMPILERS に1つずつ登録する。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from itertools import islice
from math import ceil

from ortools.sat.python import cp_model

from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import ROUGH
from seeft_normalize.schema import Constraint, IntermediateSchema, belongs

from .declarations import ROSTER_PARAMS, staffed_tasks
from .people import Placement, place

SCALE = 1000  # soft の点を整数にする倍率
NAME_FIRST = 100  # person の決まり1つを、member の決まりいくつ分より優先するか
_Row = dict[str, cp_model.IntVar]  # 局 → 人数


@dataclass
class HeadcountPlan:
    # (task_id, slot_id) → 局 → 人数
    counts: dict[tuple[str, str], dict[str, int]] = field(default_factory=dict)
    meals: dict[tuple[str, str], str] = field(default_factory=dict)  # (人, コマ) → 食事の task_id
    short: dict[str, int] = field(default_factory=dict)  # コマ → 最低人数を割ったタスクの数
    shortages: int = 0        # その合計
    shortage_bound: int = 0   # 不足を1つの業務に集めない限り、これより少なくはできないと証明できた数
    gathered: dict[str, int] = field(default_factory=dict)  # 不足を1つの業務に集めてよいときの short
    labels: dict[tuple[str, str], str] = field(default_factory=dict)  # 区別した人の札(people.py)
    soft_optimal: bool = True  # 人数の点が最大だと証明できたか
    seconds: float = 0

    @property
    def fewest(self) -> int:
        """不足を1つの業務に集めてよければ、ここまで減らせる件数。"""
        return sum(self.gathered.values())


@dataclass
class _Model:
    """1コマ分のモデル。"""
    slot_id: str
    size: int  # 出勤できる人数の合計
    cp: cp_model.CpModel
    counts: dict[str, dict[str, cp_model.IntVar]] = field(default_factory=dict)  # タスク → 局
    needs: list[tuple[str, int]] = field(default_factory=list)  # (タスク, 最低人数)
    shortages: list[cp_model.IntVar] = field(default_factory=list)
    missing: list[cp_model.IntVar] = field(default_factory=list)  # 最低人数に足りない人数
    rough: list[list[tuple[int, cp_model.IntVar, cp_model.IntVar]]] = field(  # ROUGH の割合ごとの
        default_factory=lambda: [[] for _ in ROUGH])  # (足りなくてよい人数, 足りない人数, それを超えたか)
    rewards: list = field(default_factory=list)  # soft の点(SCALE 倍の整数)
    has_target: set[str] = field(default_factory=set)  # 適性人数が宣言されたタスク
    apart: set[str] = field(default_factory=set)  # 区別した人の札
    unmet: list = field(default_factory=list)   # 守れない person・member の決まり
    wishes: list = field(default_factory=list)  # そのうち「できれば」のもの

    @classmethod
    def create(cls, sid: str, tasks: list[str], capacity: Counter[str], cp: cp_model.CpModel,
               eating: dict[str, list], allowed: dict[tuple[str, str], set[str]]) -> _Model:
        """eating は、局 → そのコマに食事中の人数を表す変数(足し合わせる)。

        allowed は、区別した人(局の代わりの札)が入れる業務。ないものは、どの業務にも入れる。
        """
        m = cls(sid, sum(capacity.values()), cp, apart={b for b in capacity if (b, sid) in allowed})
        for tid in tasks:
            m.counts[tid] = {b: m.cp.new_int_var(0, n, "") for b, n in sorted(capacity.items())
                             if tid in allowed.get((b, sid), (tid,))}
        for b, n in capacity.items():
            m.cp.add(sum(row[b] for row in m.counts.values() if b in row) + sum(eating.get(b, [])) <= n)
        return m


def _staff_min(c: Constraint, m: _Model, row: _Row) -> None:
    n = c.params["n"]
    if n > 0:
        m.needs.append((c.params["task_id"], n))
        short = m.cp.new_bool_var("")
        missing = m.cp.new_int_var(0, n, "")
        # only_enforce_if より線形の式の方が、下限の証明がずっと速い
        m.cp.add(sum(row.values()) + missing >= n)
        m.cp.add(missing <= n * short)
        m.shortages.append(short)
        m.missing.append(missing)
        for out, ratio in zip(m.rough, ROUGH):
            if (spare := n - ceil(ratio * n)) > 0:  # 0 なら、最低人数を割ったかどうかと同じ
                far = m.cp.new_bool_var("")
                m.cp.add(missing <= spare + (n - spare) * far)
                out.append((spare, missing, far))
            else:
                out.append((0, missing, short))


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
    others = sum(x for b, x in row.items() if not belongs(b, owner))
    if c.params["level"] == 3:  # 区別した人は、入れる業務だけに絞ってある。指名された他局の人は入れる
        m.cp.add(sum(x for b, x in row.items() if not belongs(b, owner) and b not in m.apart) == 0)
    else:  # L2: 担当局の人がいなければ、ほかの局の人も置かない
        attended = m.cp.new_bool_var("")
        m.cp.add(sum(x for b, x in row.items() if belongs(b, owner)) >= attended)
        m.cp.add(others <= m.size * attended)


# 1つのタスク × コマについて、制約をモデルに加える
COMPILERS: dict[str, Callable[[Constraint, _Model, _Row], None]] = {
    "staff_min": _staff_min,
    "staff_max": _staff_max,
    "staff_opt": _staff_opt,
    "level_fit": _level_fit,
}
# 宣言がなくても常に守るので、モデルに加える処理がない type
ALWAYS_ON = {"uniqueness", "availability"}
CROSS_SLOT = {"meal", "person", "member"}  # コマをまたぐか、人を区別するので、plan_headcount で直接扱う type


def _people(m: _Model, people: Placement, ctx: EvalContext, capacity: Counter[str],
            eating: dict[str, list], fed: Container[tuple[str, str]]) -> None:
    """person・member の決まりのうち、このコマで守れないものを表す変数を加える。"""
    def want(tid: str, pids: list[str], soft: bool) -> None:
        labels = [b for p in pids if (b := people.label(ctx, p, m.slot_id)) in capacity]
        if not labels:
            return
        there = sum(row[b] for b in labels if b in (row := m.counts.get(tid, {})))
        # 1人しかいなければ、その人が食事中でもよい
        meal = sum(eating.get(labels[0], [])) if len(labels) == 1 else 0
        lost = m.cp.new_bool_var("")
        m.cp.add(there + meal + lost >= 1)
        (m.wishes if soft else m.unmet).append(lost if soft else NAME_FIRST * lost)

    for (pid, sid), (tid, soft) in people.fixed.items():
        if sid == m.slot_id:
            want(tid, [pid], soft)
    for r in people.any_of.get(m.slot_id, ()):
        want(r.task_id, list(r.people), r.rule.hardness != "hard")
    for q in people.quotas.get(m.slot_id, ()):
        here = [p for p in q.who if (p, m.slot_id) not in ctx.unavailable]
        labels = sorted({b for p in here if (b := people.label(ctx, p, m.slot_id)) in capacity})
        row, soft = m.counts.get(q.task_id, {}), q.rule.hardness != "hard"
        there = sum(row[b] for b in labels if b in row)
        if q.low:
            if len(here) <= q.low:  # 代わりがいなければ、食事中でもよい
                there += sum(x for b in labels for x in eating.get(b, []))
                there += sum((p, m.slot_id) in fed for p in here)
            missing = m.cp.new_int_var(0, q.low, "")
            m.cp.add(there + missing >= q.low)
            if soft:
                m.wishes.append(missing)
            else:
                lost = m.cp.new_bool_var("")
                m.cp.add(missing <= q.low * lost)
                m.unmet.append(lost)
                m.missing.append(missing)
        if q.high is not None:
            over = m.cp.new_int_var(0, m.size if soft else 0, "")
            m.cp.add(there <= q.high + over)
            m.wishes += [over] if soft else []


def _solve(cp: cp_model.CpModel, models: list[_Model], extra: list[cp_model.IntVar],
           time_limit: float, seed: int, plan: HeadcountPlan) -> tuple[int, dict]:
    """食事の時間帯など、同時に決める必要のあるコマをまとめて解き、人数を plan に書き込む。

    返すのは (不足の下限, extra の値)。下限は、不足の件数がこれより減らないと証明できた数。
    extra は人数のほかに答えを知りたい変数で、今は食事を始める時刻ごとの人数。
    """
    solver = best = None  # 最後に解いたものと、最後に解が見つかったもの
    variables = [x for m in models for row in m.counts.values() for x in row.values()] + extra
    values: dict[int, int] = {}

    def run() -> int:
        """解いて、見つかった解を best と values に残す。時間切れなら前の段階の解を使い続ける。"""
        nonlocal solver, best
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.random_seed = seed
        # 実時間ではなく計算量で打ち切る。混み具合で結果が変わらないようにするため
        solver.parameters.max_deterministic_time = time_limit
        # 既定の設定では、44th の2日目・準備日の一部のコマで下限を証明できなかった
        solver.parameters.linearization_level = 2
        solver.parameters.symmetry_level = 0
        status = solver.solve(cp)
        plan.seconds += solver.wall_time
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            best = solver
            cp.clear_hints()
            for x in variables:
                values[x.index] = solver.value(x)
                cp.add_hint(x, solver.value(x))
        elif status != cp_model.UNKNOWN or not values:
            raise RuntimeError(f"{models[0].slot_id}: 解が見つからない"
                               f"({solver.status_name(status)})")
        return status

    def keep(terms: list) -> None:
        """これまでに見つけた解より、悪くしない。"""
        cp.add(sum(terms) <= sum(best.value(x) for x in terms))

    def count_short(into: dict[str, int]) -> None:
        for m in models:
            into[m.slot_id] = sum(sum(values[x.index] for x in m.counts[tid].values()) < n for tid, n in m.needs)

    if unmet := [x for m in models for x in m.unmet]:
        cp.minimize(sum(unmet))
        run()
        keep(unmet)
    shortages = [x for m in models for x in m.shortages]
    cp.minimize(sum(shortages))
    run()
    bound = ceil(solver.best_objective_bound - 1e-6)
    count_short(plan.gathered)
    # 大きく足りない業務がなければ、解き直さなくてよい
    if any(best.value(lack) > spare for m in models for level in m.rough for spare, lack, _ in level):
        for i in range(len(ROUGH)):
            far = [x for m in models for _, _, x in m.rough[i]]
            cp.minimize(sum(far))
            run()
            keep(far)
        cp.minimize(sum(shortages))
        run()
        bound = max(bound, ceil(solver.best_objective_bound - 1e-6))
    keep(shortages)

    missing = [x for m in models for x in m.missing]
    cp.minimize(sum(missing))
    run()
    keep(missing)

    if wishes := [x for m in models for x in m.wishes]:
        cp.minimize(sum(wishes))
        run()
        keep(wishes)

    # 適性人数の宣言がないタスクには、必要以上に人を置かない
    extra_staff = sum(x for m in models for tid, row in m.counts.items()
                      if tid not in m.has_target for x in row.values())
    cp.maximize(sum(x for m in models for x in m.rewards) - extra_staff)
    plan.soft_optimal &= run() == cp_model.OPTIMAL
    count_short(plan.short)
    for m in models:
        for tid, row in m.counts.items():
            plan.counts[tid, m.slot_id] = {b: values[x.index] for b, x in row.items()
                                           if values[x.index]}
    return bound, {x.index: values[x.index] for x in extra}


def plan_headcount(schema: IntermediateSchema, constraints: Iterable[Constraint],
                   time_limit: float = 5, seed: int = 0) -> HeadcountPlan:
    """time_limit は1コマ・1段階あたりの計算量の上限(およそ秒)。constraints は検証済みのものを渡す。

    食事がある時間帯は、誰がいつ食べるかと人数配置を1つのモデルで解く。
    食事は必ず全員に入れ、そのうえで不足が最小になる時刻を選ぶ。
    """
    ctx, constraints = EvalContext(schema, []), list(constraints)
    by_task = defaultdict(list)
    meals = []
    for c in constraints:
        if c.type == "meal":
            meals.append((ctx.active_slots(ctx.tasks[c.params["task_id"]]), c.params))
        elif c.type not in ALWAYS_ON | CROSS_SLOT | ROSTER_PARAMS.keys():
            by_task[c.params["task_id"]].append(c)
    # 食事は宣言があるときだけ、別に扱う
    active = {t.task_id: set(ctx.active_slots(t)) for t in staffed_tasks(ctx, constraints)}
    people = place(ctx, constraints, active)
    plan = HeadcountPlan(labels=people.labels)
    bounds: list[tuple[set[str], int]] = []  # (コマ, 不足の下限)

    def model(sid: str, cp: cp_model.CpModel, eating: dict[str, list] | None = None) -> _Model:
        capacity = Counter(people.label(ctx, p.person_id, sid) for p in schema.people if (p.person_id, sid)
                           not in ctx.unavailable and (p.person_id, sid) not in plan.meals)
        m = _Model.create(sid, [tid for tid, slots in active.items() if sid in slots],
                          capacity, cp, eating or {}, people.allowed)
        _people(m, people, ctx, capacity, eating or {}, plan.meals)
        for tid, row in m.counts.items():
            for c in by_task[tid]:
                COMPILERS[c.type](c, m, row)
        return m

    done: set[str] = set()
    for window, params in sorted(meals, key=lambda x: x[0]):
        n, cp = params["slots"], cp_model.CpModel()
        # 同じ局で、食べ始められる時刻が同じ人は区別しない
        groups: dict[tuple[tuple[str, ...], tuple[int, ...]], list[str]] = defaultdict(list)
        for pid in sorted(ctx.people):
            free = [(pid, s) not in ctx.unavailable and (pid, s) not in plan.meals for s in window]
            starts = tuple(i for i in range(len(window) - n + 1) if all(free[i:i + n]))
            if starts:
                groups[tuple(people.label(ctx, pid, s) for s in window), starts].append(pid)
        begin = {}  # (グループ, 開始) → 人数
        eating: list[dict[str, list]] = [defaultdict(list) for _ in window]
        for key, pids in groups.items():
            bureaus, starts = key  # 局は、コマによって札に変わることがある
            for i in starts:
                begin[key, i] = cp.new_int_var(0, len(pids), "")
                for k in range(i, i + n):
                    eating[k][bureaus[k]].append(begin[key, i])
            cp.add(sum(begin[key, i] for i in starts) == len(pids))
        if not begin:
            continue
        models = [model(sid, cp, eat) for sid, eat in zip(window, eating)]
        bound, chosen = _solve(cp, models, list(begin.values()), time_limit * len(window), seed, plan)
        # 時間帯が前の食事と重なったら、前に求めた下限はもう使えない
        bounds = [(s, 0 if s & set(window) else b) for s, b in bounds]
        bounds.append((set(window), 0 if done & set(window) else bound))
        done |= set(window)
        for key, pids in groups.items():
            queue = iter(pids)
            for i in key[1]:
                for pid in islice(queue, chosen[begin[key, i].index]):
                    plan.meals.update({(pid, s): params["task_id"] for s in window[i:i + n]})
    for sid in ctx.slots:
        if sid not in done:
            cp = cp_model.CpModel()
            m = model(sid, cp)
            if m.counts:
                bounds.append(({sid}, _solve(cp, [m], [], time_limit, seed, plan)[0]))
    plan.shortages = sum(plan.short.values())
    plan.shortage_bound = sum(b for _, b in bounds)
    return plan
