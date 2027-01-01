"""配置人数に個人を割り当て、休憩・移動・交代・負担・細切れ(S1・S3–S9)が良くなるように組み替える。

1. compiler.py が決めた人数に、前のコマの仕事を続けられる人から順に当てはめる
2. 2人の予定を入れ替える、1人を外す・足す・別の業務に回す、を多数試し、
   ペナルティが減るものを採る(焼きなまし法)

守ること(H1–H5・H8–H10): 最低人数を割るタスク × コマと足りない人数は、1 の時点より増やさない。
最大人数・レベル・不在も必ず守り、食事は時間帯の中で動かすだけで、なくさない。compiler.py が証明した「これ以上は減らせない」はそのまま残る。
person・member の決まり(H9・H10)は、1 の時点で守れているものを崩さない。
人数は適性人数(S2)から離れることがある。休憩に回す人を作るため。

1つの CP-SAT モデルにしないのは、人 × コマ × タスクの変数が23万を超え、解き切れないため。
この段階の結果は最適とは証明できないが、試す回数で打ち切るので、同じ入力なら必ず同じ結果になる。

採点の抜け穴を突かないための決めごと
- 移動・交代・細切れは、良いものの割合ではなく悪いものの数を減らす。
  割合だと、良いものを増やすだけで上がってしまう
- 仕事が1コマもない人を増やさない(採点は、仕事がある人だけを対象にするため)
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import accumulate, groupby

from seeft_eval.config import load_config
from seeft_eval.context import EvalContext
from seeft_eval.people_rules import PeopleRules
from seeft_eval.soft_scores import (
    REST_SLOTS, is_rest_exempt, move_rule, rest_pattern, strain)
from seeft_normalize.schema import AssignStatus, Assignment, Constraint, IntermediateSchema, belongs

from .compiler import HeadcountPlan
from .declarations import ROSTER_PARAMS, staffed_tasks

IDLE, AWAY = -1, -2  # -3 以下は食事(食事ごとに1つずつ小さくする)
STEPS = 3_000_000    # 組み替えを試す回数。44th の1日分で約30秒
CHOP_FACTOR = 3      # 組み替えの間だけ、細切れ(S9)を配点の何倍で効かせるか。44th の3日分では、
                     # 合計点はほぼ同じ(-0.4〜+1.0)のまま、S9 が 0.78〜0.84 から 0.90〜0.94 に上がった
TYPICAL_STINT = 4    # 仕事1回の平均の長さの見込み(コマ)。1日の仕事の回数を見積もるのに使う
HOT, COLD = 0.01, 0.0005  # 焼きなましの温度(点)。1回の組み替えで動くのは 0.01 点前後


def _initial(ctx: EvalContext, plan: HeadcountPlan) -> dict[tuple[str, str], str]:
    """前のコマと同じ仕事を続けられる人を残し、足りない分は稼働の少ない人から入れる。"""
    load: Counter[str] = Counter()
    label = lambda pid, sid: plan.labels.get((pid, sid)) or ctx.people[pid].bureau
    previous: dict[str, str] = {}
    out = {}
    for sid in ctx.slots:
        need = {(tid, b): n for (tid, s), row in plan.counts.items() if s == sid
                for b, n in row.items()}
        free = {pid for pid in ctx.people
                if (pid, sid) not in ctx.unavailable and (pid, sid) not in plan.meals}
        now: dict[str, str] = {}
        for pid, tid in previous.items():
            key = (tid, label(pid, sid))
            if pid in free and need.get(key, 0) > 0:
                now[pid] = tid
                need[key] -= 1
        for (tid, bureau), n in sorted(need.items()):
            spare = sorted((p for p in free - now.keys() if label(p, sid) == bureau),
                           key=lambda p: (load[p], p))
            now.update(dict.fromkeys(spare[:n], tid))
        load.update(now.keys())
        previous = now
        out.update({(pid, sid): tid for pid, tid in now.items()})
    return out


@dataclass
class _Rules:
    """宣言された soft の重みと params。宣言がない type は重み0で、考慮しない。"""
    weight: dict[str, float]
    params: dict[str, dict]

    @classmethod
    def of(cls, constraints: Iterable[Constraint]) -> _Rules:
        found = {c.type: c for c in constraints if c.type in ROSTER_PARAMS}
        return cls({t: found[t].weight if t in found else 0.0 for t in ROSTER_PARAMS},
                   {t: c.params for t, c in found.items()})


@dataclass
class _Person:
    """1人の1日から決まる値。"""
    cost: float
    load: int      # 稼働コマ
    blocks: int    # 休憩の回数
    longest: int   # 休みなしに働く最長のコマ数


@dataclass
class _Search:
    ctx: EvalContext
    constraints: list[Constraint]
    staff_weight: float  # 適性人数(S2)の配点。個々の staff_opt の weight は、タスク間の比として使う
    rows: list[list[int]] = field(default_factory=list)  # 人 → コマごとのタスク番号

    def __post_init__(self) -> None:
        ctx = self.ctx
        self.slots = list(ctx.slots)
        self.people = list(ctx.people.values())
        self.tasks = staffed_tasks(ctx, self.constraints)
        self.index = {t.task_id: i for i, t in enumerate(self.tasks)}
        self.n_slots = len(self.slots)
        bureaus = {b: i for i, b in enumerate(sorted({p.bureau for p in self.people}))}
        self.bureau = [bureaus[p.bureau] for p in self.people]
        owner = [t.owner_bureau for t in self.tasks]

        at = {sid: s for s, sid in enumerate(self.slots)}
        self.active = [[at[sid] for sid in ctx.active_slots(t)] for t in self.tasks]
        self.open = [[False] * self.n_slots for _ in self.tasks]
        for i, slots in enumerate(self.active):
            for s in slots:
                self.open[i][s] = True
        self.open_at = [[i for i in range(len(self.tasks)) if self.open[i][s]]
                        for s in range(self.n_slots)]

        self.min_staff = [0] * len(self.tasks)
        self.max_staff = [len(self.people)] * len(self.tasks)
        self.level = [1] * len(self.tasks)
        target: dict[int, tuple[int, float]] = {}
        for c in self.constraints:
            i = self.index.get(c.params.get("task_id"))
            if i is None:
                continue
            if c.type == "staff_min":
                self.min_staff[i] = max(self.min_staff[i], c.params["n"])
            elif c.type == "staff_max":
                self.max_staff[i] = min(self.max_staff[i], c.params["n"])
            elif c.type == "level_fit":
                self.level[i] = c.params["level"]
                owner[i] = c.params["owner_bureau"]
            elif c.type == "staff_opt" and c.params["n"]:
                target[i] = (c.params["n"], c.weight)
        self.people_rules = PeopleRules.of(ctx, self.constraints)
        who = {p.person_id: i for i, p in enumerate(self.people)}
        # 担当局の人でなくても、レベル3の業務に入れる (人, 業務)
        self.guests = {(who[p], self.index[t]) for t, p in self.people_rules.exempt if t in self.index}
        self.outsiders = {p for p, _ in self.guests}
        for r in self.people_rules.invited:  # 人数が未定の業務には、指名された人だけを入れる
            if r[0] in ctx.undecided and not any(
                    c.type.startswith("staff_") and c.params["task_id"] == r[0] for c in self.constraints):
                self.max_staff[self.index[r[0]]] = sum(t == r[0] for t, _ in self.people_rules.invited)
        # 局 × タスク → その局の人が担当局の人か
        self.own = [[belongs(b, o) for o in owner] for b in bureaus]
        total = sum(w * len(self.active[i]) for i, (_, w) in target.items()) or 1
        # 人数 → S2 のペナルティ
        self.staff_cost = []
        for i in range(len(self.tasks)):
            # 適性人数の宣言がないタスクには、必要以上に人を置かない
            opt, w = target.get(i, (0, 0.0))
            self.staff_cost.append([
                self.staff_weight * w / total * min(1.0, abs(n - opt) / opt) if opt
                else 1e-3 * max(0, n - self.min_staff[i])
                for n in range(len(self.people) + 1)])

        self.rules = _Rules.of(self.constraints)
        params = self.rules.params
        rest = params.get("break", {})
        fair = params.get("break_fairness", {})
        self.block = rest.get("block_len_slots", 4)
        self.min_blocks = rest.get("min_blocks", 0)
        # 休憩とみなす上限。超えた空き時間は、割り当てなしのまま残す
        self.max_blocks = max(self.min_blocks, -(-fair.get("target_slots", 0) // self.block))
        self.far = [[False] * len(self.tasks) for _ in self.tasks]
        if "warp" in params:
            rule = move_rule(params["warp"])
            self.far = [[rule(a, b) for b in self.tasks] for a in self.tasks]
        self.move_slots = params.get("warp", {}).get("move_slots", 1)
        # 連続稼働のコマ数 → S7 の減点の割合
        self.strain = [strain(n, params["fatigue"]) if "fatigue" in params else 0.0
                       for n in range(self.n_slots + 1)]
        self.max_load = params.get("wish", {}).get("max_load_ratio", 0.0)
        # タスク → 続けたコマ数 → S9 の減点の割合
        goals = [min(params["stint"]["min_slots"], len(a)) if "stint" in params else 0
                 for a in self.active]
        self.choppy = [[max(0.0, 1 - n / g) if g else 0.0 for n in range(self.n_slots + 1)]
                       for g in goals]
        self.needs_rest = [not is_rest_exempt(p) for p in self.people]

    # ---- 状態 ----

    def load(self, placed: dict[tuple[str, str], str], meals: dict[tuple[str, str], str]) -> None:
        self.meal_ids = sorted(set(meals.values()))
        code = {tid: AWAY - 1 - i for i, tid in enumerate(self.meal_ids)}
        at = {sid: s for s, sid in enumerate(self.slots)}
        # 食事の記号 → (時間帯のコマ, 1人が使うコマ数)
        self.windows = {}
        for c in self.constraints:
            if c.type == "meal" and (tid := c.params["task_id"]) in code:
                self.windows[code[tid]] = (
                    [at[sid] for sid in self.ctx.active_slots(self.ctx.tasks[tid])],
                    c.params["slots"])
        self.rows = [[self.index[placed[p.person_id, sid]] if (p.person_id, sid) in placed
                      else code[meals[p.person_id, sid]] if (p.person_id, sid) in meals
                      else AWAY if (p.person_id, sid) in self.ctx.unavailable else IDLE
                      for sid in self.slots] for p in self.people]
        self.free = [sum(v != AWAY for v in row) for row in self.rows]
        # 仕事のある人だけを組み替える。全員が対象外になる項目はない
        self.workers = [i for i, row in enumerate(self.rows) if max(row) >= 0]
        n = len(self.tasks)
        self.count = [[0] * self.n_slots for _ in range(n)]    # 配置人数
        self.owners = [[0] * self.n_slots for _ in range(n)]   # うち担当局の人数
        self.stay = [[0] * self.n_slots for _ in range(n)]     # 次のコマにも残る人数
        for p, row in enumerate(self.rows):
            for s, v in enumerate(row):
                if v >= 0:
                    self.count[v][s] += 1
                    self.owners[v][s] += self.own[self.bureau[p]][v]
                    self.stay[v][s] += s + 1 < self.n_slots and row[s + 1] == v
        self._watch(at)
        self._count_members(at)
        self.floor = [[min(self.min_staff[t], c) for c in row] for t, row in enumerate(self.count)]

        # 割合の分母。探索中は固定する
        w, k = self.rules.weight, max(1, len(self.workers))
        cells = sum(v >= 0 for row in self.rows for v in row)
        stints = cells / TYPICAL_STINT
        pairs = sum(max(0, len(a) - 1) for a in self.active)
        self.w_wish, self.w_fatigue = w["wish"] / k, w["fatigue"] / k
        self.w_break = w["break"] / max(1, cells)
        self.w_warp = w["warp"] / max(1, stints)
        self.w_stint = CHOP_FACTOR * w["stint"] / max(1, stints)
        self.w_handover = w["handover"] / max(1, pairs)

        self.state = {p: self.person(p, self.rows[p]) for p in self.workers}
        self.total_load = sum(x.load for x in self.state.values())
        self.near = [sum(abs(v - x.load) for x in self.state.values())
                     for v in range(self.n_slots + 1)]  # 稼働 v の人と全員との差の合計
        self.spread = sum(self.near[x.load] for x in self.state.values()) / 2
        self.rest = [0] * (self.max_blocks + 1)  # 休憩の回数 → 人数
        for p in self.workers:
            if self.needs_rest[p]:
                self.rest[self.state[p].blocks] += 1
        self.rest_cost = self.break_cost(self.rest)

    def _watch(self, at: dict[str, int]) -> None:
        """person の決まりを、人ごとの予定から確かめられる形にする。"""
        who = {p.person_id: i for i, p in enumerate(self.people)}
        self.always = defaultdict(list)  # 人 → [(業務, コマ, いなくてよいコマ数)]
        self.any_of = defaultdict(list)  # 人 → [(業務, コマ → 出勤できる人)]
        self.banned = defaultdict(list)  # 人 → [(コマ, 業務。すべてなら None)]
        for a in self.people_rules.always:
            p, t, slots = who[a.pid], self.index[a.task_id], [at[s] for s in a.slots]
            self.always[p].append((t, slots, max(a.leave, self._missing(self.rows[p], t, slots))))
        for r in self.people_rules.any_of:
            here = {at[s]: [who[p] for p in r.people if (p, s) not in self.ctx.unavailable] for s in r.slots}
            for p in r.people:
                self.any_of[who[p]].append((self.index[r.task_id], here))
        for (pid, sid), bans in self.people_rules.banned.items():
            self.banned[who[pid]] += [(at[sid], self.index.get(t, -1) if t else None) for t, _ in bans]
        self.named = {*self.always, *self.any_of, *self.banned}

    def _count_members(self, at: dict[str, int]) -> None:
        """member の決まりを、(業務, コマ) ごとに確かめられる形にする。"""
        who = {p.person_id: i for i, p in enumerate(self.people)}
        self.closed: dict[tuple[int, int], set[int]] = defaultdict(set)  # → 入れない人
        self.quotas = defaultdict(list)  # → [[数える人, 下限, 上限, いまの人数]]
        for (tid, sid), bans in self.people_rules.closed.items():
            if tid in self.index:
                self.closed[self.index[tid], at[sid]] |= {who[p] for people, _ in bans for p in people}
        for q in self.people_rules.quotas:
            if (t := self.index.get(q.task_id)) is None:
                continue
            people = {who[p] for p in q.who}
            for s in (at[sid] for sid in q.slots):
                n = sum(self.rows[p][s] == t for p in people)
                self.quotas[t, s].append([people, min(q.low, n), max(n, len(people) if q.high is None else q.high), n])
        self.strict = {t for t, _ in [*self.closed, *self.quotas]}  # member の決まりがある業務

    def members_ok(self, moves: list[tuple[int, int, int | None, int | None]]) -> list[tuple[list, int]] | None:
        """moves は (業務, コマ, 出る人, 入る人)。member の決まりを今より破らなければ、人数の変化を返す。"""
        changes = []
        for t, s, p, q in moves:
            if q is not None and q in self.closed.get((t, s), ()):
                return None
            for quota in self.quotas.get((t, s), ()):
                people, low, high, n = quota
                if d := (q in people) - (p in people):
                    if not low <= n + d <= high:
                        return None
                    changes.append((quota, d))
        return changes

    @staticmethod
    def _missing(row: list[int], t: int, slots: list[int]) -> int:
        return sum(row[s] != t and row[s] >= AWAY for s in slots)

    def rules_ok(self, changes: list[tuple[int, list[int]]]) -> bool:
        """予定を変えても、person の決まりを今より破らないか。"""
        new = dict(changes)

        def met(rows, t: int, s: int, people: list[int]) -> bool:
            return any(rows(p)[s] == t for p in people) or (len(people) == 1 and rows(people[0])[s] < AWAY)

        for p, row in changes:
            if p not in self.named:
                continue
            if any(row[s] >= 0 if t is None else row[s] == t for s, t in self.banned.get(p, ())):
                return False
            if any(self._missing(row, t, slots) > most for t, slots, most in self.always.get(p, ())):
                return False
            for t, here in self.any_of.get(p, ()):
                for s, people in here.items():
                    if row[s] != self.rows[p][s] and met(self.rows.__getitem__, t, s, people) \
                            and not met(lambda q: new.get(q) or self.rows[q], t, s, people):
                        return False
        return True

    def person(self, p: int, row: list[int]) -> _Person:
        """休憩と連続稼働の数え方は soft_scores.rest_pattern と同じ。速くするため別に書いている。"""
        load = bad = short = longest = stretch = gap = rest = blocks = waiting = 0
        last = -1
        for v, g in groupby(row):
            n = len(list(g))
            if v >= 0:
                load += n
                stretch += n
                longest = max(longest, stretch)
                blocks += waiting
                short += self.choppy[v][n]
                if last >= 0:
                    bad += v != last and gap < self.move_slots and self.far[last][v]
                last, gap, rest, waiting = v, 0, 0, 0
            elif v == AWAY:
                stretch = rest = 0
            else:  # 空きか食事。続いていれば、合わせて1時間で休みとみなす
                gap += n
                rest += n
                if rest >= REST_SLOTS:
                    stretch = 0
                if v == IDLE and n >= REST_SLOTS <= load:
                    waiting += n // self.block
        blocks = min(blocks, self.max_blocks)
        cost = bad * self.w_warp + short * self.w_stint + self.strain[longest] * self.w_fatigue
        if load:
            room = (1 - load / self.free[p]) / (1 - self.max_load)
            cost += self.w_wish * max(0.0, 1 - room)
            if self.needs_rest[p] and blocks < self.min_blocks:
                cost += self.w_break * load
        return _Person(cost, load, blocks, longest)

    def break_cost(self, rest: list[int]) -> float:
        """S8 のペナルティ。採点と同じ式を、休憩の回数ごとの人数から計算する。"""
        params, n = self.rules.params.get("break_fairness"), sum(rest)
        if not params or not n:
            return 0.0
        weight, total = self.rules.weight["break_fairness"], sum(k * c for k, c in enumerate(rest))
        if not total:
            return weight
        spread = sum((j - i) * a * b for i, a in enumerate(rest)
                     for j, b in enumerate(rest[i + 1:], i + 1))
        at = (n - 1) * params["low_pct"] / 100
        upto = list(accumulate(rest))
        low, high = bisect_right(upto, int(at)), bisect_right(upto, min(n - 1, int(at) + 1))
        slots = (low + (high - low) * (at - int(at))) * self.block
        return weight * (params["gini_weight"] * spread / (n * total)
                         + params["floor_weight"] * (1 - min(1.0, slots / params["target_slots"])))

    def balance_cost(self, spread: float, total: int) -> float:
        """S6 のペナルティ(ジニ係数)。"""
        return self.rules.weight["load_balance"] * spread / (len(self.workers) * total)

    def handover_cost(self) -> float:
        return self.w_handover * sum(
            self.count[t][s] > 0 and self.stay[t][s] == 0
            for t, slots in enumerate(self.active) for s in slots[:-1])

    def cost(self) -> float:
        """全体のペナルティ。"""
        return (sum(x.cost for x in self.state.values()) + self.rest_cost
                + self.balance_cost(self.spread, self.total_load) + self.handover_cost()
                + sum(self.staff_cost[t][self.count[t][s]]
                      for t, slots in enumerate(self.active) for s in slots))

    # ---- 組み替え ----

    def allowed(self, t: int, s: int, p: int, q: int) -> bool:
        """タスク t の p が q に代わってもよいか。"""
        if self.level[t] == 1:
            return True
        leaving, joining = self.bureau[p], self.bureau[q]
        if self.level[t] == 3:
            return self.own[joining][t] or (q, t) in self.guests
        if leaving == joining:
            return True
        return not self.own[leaving][t] or self.own[joining][t] or self.owners[t][s] > 1

    def try_swap(self, p: int, q: int, a: int, b: int, limit: float) -> bool:
        """2人の [a, b) を入れ替える。人数は変わらない。ペナルティの増加が limit 以下なら採る。"""
        rp, rq = self.rows[p], self.rows[q]
        sp, sq = rp[a:b], rq[a:b]
        if sp == sq:
            return False
        if min(sp) < AWAY or min(sq) < AWAY:
            # 食事は、2人とも丸ごと入っているか、同じ時刻のときだけ入れ替える
            mp, mq = [v if v < AWAY else 0 for v in sp], [v if v < AWAY else 0 for v in sq]
            if mp != mq and any(m.count(v) != self.windows[v][1]
                                for v in {*mp, *mq} - {0} for m in (mp, mq)):
                return False
        bp, bq = self.bureau[p], self.bureau[q]
        if (bp != bq or AWAY in sp or AWAY in sq or p in self.named or q in self.named
                or p in self.outsiders or q in self.outsiders):
            for i, (x, y) in enumerate(zip(sp, sq)):
                if x == y:
                    continue
                if x == AWAY or y == AWAY:
                    if x != IDLE and y != IDLE:
                        return False
                    sp[i], sq[i] = y, x  # 不在は本人に残す
                elif x >= 0 and not self.allowed(x, a + i, p, q):
                    return False
                elif y >= 0 and not self.allowed(y, a + i, q, p):
                    return False
        members = ()
        if self.strict:
            moves = [(v, i, *who) for i, (x, y) in enumerate(zip(sp, sq), a) if x != y
                     for v, who in ((x, (p, q)), (y, (q, p))) if v in self.strict]
            if (members := self.members_ok(moves)) is None:
                return False
        np, nq = rp[:a] + sq + rp[b:], rq[:a] + sp + rq[b:]
        # 残る人数が変わるのは、区間の両端だけ
        moved: dict[tuple[int, int], int] = {}
        for s in (a - 1, b - 1):
            if 0 <= s < self.n_slots - 1:
                for row, d in ((rp, -1), (rq, -1), (np, 1), (nq, 1)):
                    if (v := row[s]) >= 0 and row[s + 1] == v:
                        moved[v, s] = moved.get((v, s), 0) + d
        delta = 0.0
        for (t, s), d in moved.items():
            if d:
                old = self.stay[t][s]
                delta += self.w_handover * ((old + d == 0) - (old == 0))
        if not self.people_ok([(p, np), (q, nq)], delta, limit):
            return False
        if bp != bq:
            for i, (x, y) in enumerate(zip(sp, sq), a):
                if x != y:
                    if x >= 0:
                        self.owners[x][i] += self.own[bq][x] - self.own[bp][x]
                    if y >= 0:
                        self.owners[y][i] += self.own[bp][y] - self.own[bq][y]
        for (t, s), d in moved.items():
            self.stay[t][s] += d
        for quota, d in members:
            quota[3] += d
        return True

    def try_change(self, p: int, new: list[int], a: int, b: int, limit: float) -> bool:
        """1人の [a, b) を new のとおりに変える。人数が変わる。"""
        row, bureau = self.rows[p], self.bureau[p]
        delta = 0.0
        for s in range(a, b):
            x, t = row[s], new[s]
            if x == t:
                continue
            if x >= 0:
                n = self.count[x][s]
                if n <= self.floor[x][s]:
                    return False
                if self.level[x] == 2 and self.own[bureau][x] and n > 1 == self.owners[x][s]:
                    return False
                delta += self.staff_cost[x][n - 1] - self.staff_cost[x][n]
            if t >= 0:
                n = self.count[t][s]
                if not self.open[t][s] or n >= self.max_staff[t]:
                    return False
                if self.level[t] != 1 and not self.own[bureau][t] \
                        and ((p, t) not in self.guests if self.level[t] == 3 else not self.owners[t][s]):
                    return False
                delta += self.staff_cost[t][n + 1] - self.staff_cost[t][n]
        if new == row:
            return False
        members = ()
        if self.strict:
            moves = [(v, s, *who) for s in range(a, b) if row[s] != new[s]
                     for v, who in ((row[s], (p, None)), (new[s], (None, p))) if v in self.strict]
            if (members := self.members_ok(moves)) is None:
                return False
        touched = {(v, s) for s in range(max(0, a - 1), b) for v in (row[s], new[s]) if v >= 0}
        after = {}  # (タスク, コマ) → (人数, 次のコマにも残る人数)
        for v, s in touched:
            n, k = self.count[v][s], self.stay[v][s]
            n2 = n + (new[s] == v) - (row[s] == v)
            k2 = k
            if s + 1 < self.n_slots:
                k2 += (new[s] == v == new[s + 1]) - (row[s] == v == row[s + 1])
                if self.open[v][s + 1]:
                    delta += self.w_handover * ((n2 > 0 and k2 == 0) - (n > 0 and k == 0))
            after[v, s] = n2, k2
        if not self.people_ok([(p, new)], delta, limit):
            return False
        for (v, s), (n, k) in after.items():
            self.count[v][s], self.stay[v][s] = n, k
            if self.own[bureau][v]:
                self.owners[v][s] += (new[s] == v) - (row[s] == v)
        for quota, d in members:
            quota[3] += d
        return True

    def put(self, p: int, a: int, b: int, t: int, limit: float) -> bool:
        """1人の [a, b) を、タスク t(IDLE なら仕事なし)にする。食事と不在は動かさない。"""
        row = self.rows[p]
        if a >= b or min(row[a:b]) <= AWAY:
            return False
        return self.try_change(p, row[:a] + [t] * (b - a) + row[b:], a, b, limit)

    def move_meal(self, p: int, code: int, a: int, keep: bool, limit: float) -> bool:
        """食事の開始を a コマ目に移す。keep なら、移した先にあった仕事を元の食事の時間に回す。"""
        row = self.rows[p]
        old = row.index(code)
        n = row.count(code)
        if a == old or any(v <= AWAY and v != code for v in row[a:a + n]):
            return False
        new = [IDLE if v == code else v for v in row]
        moved = new[a:a + n]
        new[a:a + n] = [code] * n
        if keep:
            left = [s for s in range(old, old + n) if new[s] == IDLE]
            for s, v in zip(left, [v for v in moved if v >= 0]):
                new[s] = v
        return self.try_change(p, new, min(a, old), max(a, old) + n, limit)

    def people_ok(self, changes: list[tuple[int, list[int]]], delta: float, limit: float) -> bool:
        """人ごとの値を計算し直し、合計の増加が limit 以下なら予定を書き換える。"""
        if self.named and not self.rules_ok(changes):
            return False
        spread, total, near = self.spread, self.total_load, self.near
        rest = None
        done: list[tuple[int, int]] = []  # 計算済みの (前の稼働, 後の稼働)
        states = []
        for p, row in changes:
            old, new = self.state[p], self.person(p, row)
            if not new.load:
                return False
            states.append(new)
            delta += new.cost - old.cost
            if (x := old.load) != (y := new.load):
                spread += near[y] - abs(y - x) - near[x]
                for before, after in done:
                    spread += abs(y - after) - abs(y - before) - abs(x - after) + abs(x - before)
                total += y - x
                done.append((x, y))
            if old.blocks != new.blocks and self.needs_rest[p]:
                rest = rest or self.rest[:]
                rest[old.blocks] -= 1
                rest[new.blocks] += 1
        if done:
            delta += self.balance_cost(spread, total) - self.balance_cost(self.spread,
                                                                          self.total_load)
        rest_cost = self.break_cost(rest) if rest else self.rest_cost
        if delta + rest_cost - self.rest_cost > limit:
            return False
        for (p, row), new in zip(changes, states):
            self.rows[p], self.state[p] = row, new
        for x, y in done:
            for v in range(self.n_slots + 1):
                near[v] += abs(v - y) - abs(v - x)
        self.spread, self.total_load = spread, total
        self.rest, self.rest_cost = rest or self.rest, rest_cost
        return True

    def run(self, steps: int, seed: int) -> None:
        rng = random.Random(seed)
        rnd, workers, state, rows = rng.random, self.workers, self.state, self.rows
        last, k = self.n_slots, len(workers)
        mates = {b: [p for p in workers if self.bureau[p] == b] for b in set(self.bureau)}
        if not k:
            return
        cool = math.log(COLD / HOT)

        def edge(row: list[int], s: int, step: int) -> int:
            """s から step の向きに見て、最初に予定が変わる位置。"""
            v = row[s]
            while 0 <= s + step < last and row[s + step] == v:
                s += step
            return s if step < 0 else s + 1

        for i in range(steps):
            limit = -HOT * math.exp(cool * i / steps) * math.log(1 - rnd())
            # 2人選び、ペナルティの大きい方を直す
            p, other = workers[int(rnd() * k)], workers[int(rnd() * k)]
            if state[other].cost > state[p].cost:
                p = other
            row = rows[p]
            s = int(rnd() * last)
            if row[s] == AWAY:
                continue
            how = rnd()
            if how < 0.05 and self.windows:         # 食事の時刻を動かす
                code = AWAY - 1 - int(rnd() * len(self.meal_ids))
                window, n = self.windows[code]
                if code in row:
                    self.move_meal(p, code, window[int(rnd() * (len(window) - n + 1))],
                                   rnd() < 0.5, limit)
                continue
            if row[s] < AWAY:
                continue
            if how < 0.7:
                near = mates[self.bureau[p]] if rnd() < 0.7 else workers
                q = near[int(rnd() * len(near))]
                if p == q:
                    continue
                a, b = edge(row, s, -1), edge(row, s, 1)
                if how < 0.2:                       # 片方の切れ目から、もう片方の切れ目まで
                    b = edge(rows[q], s, 1)
                elif how < 0.4:
                    a = edge(rows[q], s, -1)
                elif how < 0.5:                     # 次の仕事や空きまで含める
                    if b < last:
                        b = edge(row, b, 1)
                elif how < 0.55:                    # 途中から
                    a = s
                elif how < 0.6:                     # その後の1日を全部
                    b = last
                self.try_swap(p, q, a, b, limit)
            else:
                a, b = edge(row, s, -1), edge(row, s, 1)
                if how < 0.8 and b - a > 1:         # 一部だけ
                    if rnd() < 0.5:
                        a = s
                    else:
                        b = s + 1
                options = self.open_at[s]
                t = IDLE if not options or (row[s] >= 0 and rnd() < 0.5) \
                    else options[int(rnd() * len(options))]
                if t >= 0:                          # 開いている時間だけに縮める
                    a = max(a, self.active[t][0])
                    b = min(b, self.active[t][-1] + 1)
                self.put(p, a, b, t, limit)

    # ---- 出力 ----

    def assignments(self) -> list[Assignment]:
        by_worker = {p: self.breaks(self.rows[p]) for p in self.workers}
        out = []
        for s, sid in enumerate(self.slots):
            for p, person in enumerate(self.people):
                v = self.rows[p][s]
                status = (AssignStatus.assigned if v >= 0 or v < AWAY else AssignStatus.unavailable
                          if v == AWAY else AssignStatus.break_ if s in by_worker.get(p, ())
                          else AssignStatus.unassigned)
                out.append(Assignment(person_id=person.person_id, slot_id=sid, status=status,
                                      task_id=self.tasks[v].task_id if v >= 0 else
                                      self.meal_ids[AWAY - 1 - v] if v < AWAY else None))
        return out

    def breaks(self, row: list[int]) -> set[int]:
        """休憩にするコマ。person() が数えた空きを、前から順に使う。"""
        end = max(s for s, v in enumerate(row) if v >= 0)
        out: set[int] = set()
        s = load = 0
        left = self.max_blocks
        for v, g in groupby(row[:end]):
            n = len(list(g))
            if v >= 0:
                load += n
            elif v == IDLE and n >= REST_SLOTS <= load:
                k = min(left, n // self.block)
                # 余りがあれば、休憩の前を1コマ空けて移動に使えるようにする
                start = s + (n > k * self.block)
                out |= set(range(start, start + k * self.block))
                left -= k
            s += n
        return out


def assign_people(schema: IntermediateSchema, plan: HeadcountPlan,
                  constraints: Iterable[Constraint], steps: int = STEPS,
                  seed: int = 0) -> list[Assignment]:
    """steps は組み替えを試す回数。0なら人数に当てはめるだけ。"""
    ctx = EvalContext(schema, [])
    search = _Search(ctx, list(constraints), load_config().weights["staff_opt"])
    search.load(_initial(ctx, plan), plan.meals)
    search.run(steps, seed)
    return search.assignments()


@dataclass
class RestSummary:
    """休めているか。S3・S7 と同じ数え方。"""
    targets: int            # 休憩を取るべき人(執行部などを除く、仕事のある人)
    rested: int             # うち、決められた回数の休憩を取れた人
    overworked: Counter[str]  # 1時間以上の休みなしに、上限を超えて働く人(局 → 人数)


def summarize_rest(schema: IntermediateSchema, shift: list[Assignment]) -> RestSummary:
    config = load_config()
    block, limit = config.break_.block_len_slots, config.fatigue.max_consecutive_slots
    ctx = EvalContext(schema, shift)
    targets = [pid for pid in ctx.workers if not is_rest_exempt(ctx.people[pid])]
    out = RestSummary(len(targets), 0, Counter())
    for pid in ctx.workers:
        stretches, breaks = rest_pattern(ctx.day(pid))
        out.rested += pid in targets and sum(n // block for n in breaks) >= config.break_.min_blocks
        if max(stretches) > limit:
            out.overworked[ctx.people[pid].bureau] += 1
    return out
