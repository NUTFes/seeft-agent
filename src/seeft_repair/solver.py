"""手で直したところ(固定)で起きた問題を、ほかの人を少しだけ動かして直す。

全体は作り直さない。新しい問題が起きた時間帯だけを、続いているコマごとに解く。
直す前からあった不足は対象にしない。埋めようとすると、手直しと関係のない人まで動くため。

1. 人数だけで解く。同じ局の人は区別しない。次の順に小さくする
   a. 手直しで新しく起きた違反(食事 → 最低・最大人数とレベル)の数
   b. 手直しで増えた、最低人数に足りない人数
   c. 人の移動の数
2. 誰を動かすかを解く。1 で人を足した業務だけを行き先の候補にし、a と b は 1 の値のまま、
   予定が変わる人・コマ・仕事の切り替わりを少なくする。休憩中の人や、すでに長く働いている人は、
   なるべく使わない

1 の a が最小であることは証明できる(proven)。2 の変更が最小とは限らない。候補を絞っているため。

守ること
- 固定したセルは動かさない。固定した人がいる業務の人数も減らさない(最大人数を超えた分は除く)。
  会電対応に1人足した直しを、別の1人を抜いて打ち消さないため
- どの業務も、人数の過不足とレベルを、直した表より悪くしない。
  1つの業務を0人にしたり、担当局の人を全員抜いたりして、ほかの不足を消すような解を避けるため
- 食事中の人は動かさない。手直しで食事がなくなった人だけ、別の時刻に入れ直す。
  それでも食事の時間帯に問題が残るときだけ、ほかの人の食事も、同じ時間帯の中でずらして解き直す
- 誰を入れるかの決まり(H9・H10)を、今より破らない。だれか1人を入れる決まりが手直しで破れたら、
  ほかの人を入れて直す
- 仕事を足すと食事が新しく要るようになる人(昼から来る人を朝に入れるなど)は使わない
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby

from ortools.sat.python import cp_model

from seeft_eval.config import load_config
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import build_hard_constraints
from seeft_eval.people_rules import AnyOf, PeopleRules, Quota
from seeft_eval.soft_scores import rest_pattern
from seeft_export.review import Problem, find_problems, worse_problems
from seeft_method_b.declarations import staffed_tasks
from seeft_method_b.people import marks, member_groups
from seeft_normalize.schema import Assignment, AssignStatus, IntermediateSchema, belongs

Cell = tuple[str, str]  # (person_id, slot_id)
Plan = dict[Cell, str]  # セル → 業務か IDLE
IDLE = ""               # 仕事なし。業務の task_id の代わりに使う
MEAL_FIRST = 1000       # 食事は最低人数より優先する
# 変更の費用。1人の1コマを動かすのを1とした目安
MOVE = 1
FROM_BREAK = 4          # 休憩中の人を働かせる
TIRED = 2               # 1時間以上の休みなしに、上限を超えて働いている人をさらに使う
NEW_STINT = 3           # 仕事の切り替わりが増える
NEW_PERSON = 3          # 予定が変わる人が増える
BELOW_TARGET = 1        # 適性人数を下回る
SHIFT_MEAL = 6          # 食事の時刻が変わる


@dataclass
class Repair:
    shift: list[Assignment]
    slots: list[str] = field(default_factory=list)  # 組み直した時間帯
    proven: bool = True   # 新しい違反の数が、上の条件の下で最小だと証明できたか
    seconds: float = 0


def repair(schema: IntermediateSchema, before: Iterable[Assignment], edited: Iterable[Assignment],
           pinned: set[Cell], time_limit: float = 10) -> Repair:
    """before は直す前、edited は手で直したシフト。time_limit は計算1回あたりの計算量の上限(およそ秒)。"""
    before, edited = list(before), list(edited)
    ctx = EvalContext(schema, edited)
    order = list(ctx.slots)
    broken, hungry = set(), set()
    for key, p in worse_problems(find_problems(schema, before), find_problems(schema, edited)).items():
        if key[0] == "meal":
            hungry.add((key[2], key[1]))
            broken |= {order.index(s) for s in ctx.active_slots(ctx.tasks[key[1]])}
        elif not p.rest and key[0] != "outside" and p.slot is not None:
            broken.add(p.slot)
    out = Repair(edited, [order[i] for i in sorted(broken)])
    first = {(pid, sid): Assignment(person_id=pid, slot_id=sid, status=AssignStatus.unassigned)
             for pid in ctx.people for sid in order}
    first |= {(a.person_id, a.slot_id): a for a in edited}
    old, was = EvalContext(schema, before), find_problems(schema, before)

    def solve(state: dict[Cell, Assignment], block: list[int], shift: frozenset[str] = frozenset()) -> bool:
        try:
            _Block(schema, old, EvalContext(schema, state.values()), state, pinned,
                   [order[i] for i in block], hungry, time_limit, out, shift).solve()
            return True
        except _TimeUp:
            out.proven = False
            return False

    def left(state: dict[Cell, Assignment]) -> dict[tuple, Problem]:
        """人を動かせば直るかもしれない問題。"""
        return {k: p for k, p in worse_problems(was, find_problems(schema, list(state.values()))).items()
                if k[0] in ("staff_min", "staff_max", "meal") or (k[0] == "level_fit" and len(k) == 3)
                or (k[0] in ("person", "member") and k[3] is None)}

    def badness(found: dict[tuple, Problem]) -> tuple[int, int, float]:
        return (sum(k[0] == "meal" for k in found), len(found),
                sum(p.size - (was[k].size if k in was else 0) for k, p in found.items() if k[0] == "staff_min"))

    state = first
    for block in _blocks(broken):
        trial = dict(state)
        if solve(trial, block):  # 時間切れなら、この時間帯は直した表のまま残す
            state = trial

    # 食事の時間帯に残った問題は、ほかの人の食事もずらせることにして、直した表から解き直す
    windows = {t: {order.index(s) for s in ctx.active_slots(ctx.tasks[t])} for t in sorted(ctx.meals)}
    found = left(state)
    shift = {t for t, w in windows.items() if any(
        k[1] == t if k[0] == "meal" else k[0] != "staff_max" and p.slot in w for k, p in found.items())}
    area = set().union(*(windows[t] for t in shift))
    for _ in windows:  # 解き直す範囲にかかる、入れ直し中の食事も範囲に含める
        area = area.union(*(windows[t] for _, t in hungry if windows[t] & area))
    for block in _blocks(area):
        trial = state | {(pid, order[i]): first[pid, order[i]] for pid in ctx.people for i in block}
        if solve(trial, block, frozenset(shift)) and badness(new := left(trial)) < badness(found):
            state, found = trial, new
    out.shift = list(state.values())
    return out


def _blocks(slots: set[int]) -> list[list[int]]:
    """続いているコマごとに分ける。"""
    out: list[list[int]] = []
    for i in sorted(slots):
        if out and out[-1][-1] == i - 1:
            out[-1].append(i)
        else:
            out.append([i])
    return out


class _TimeUp(Exception):
    """決めた計算量のうちに、解が1つも見つからなかった。"""


@dataclass
class _Goals:
    """1つのモデルで小さくするもの。"""
    violations: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    costs: list = field(default_factory=list)


@dataclass
class _Eaters:
    """食事の選び方が同じ人たち。人数を決める段階では区別しない。"""
    people: list[str]
    task_id: str
    spans: list[list[str]]  # 食事を入れられるコマの並び
    now: int | None         # いまの食事が spans の何番目か。食事がなくなった人は None


@dataclass
class _Block:
    schema: IntermediateSchema
    old: EvalContext  # 直す前
    ctx: EvalContext  # いまの状態(この時間帯より前の組み直しを含む)
    state: dict[Cell, Assignment]
    pinned: set[Cell]
    slots: list[str]
    hungry: set[tuple[str, str]]  # (食事がなくなった人, 食事)
    time_limit: float
    result: Repair
    shift: frozenset[str] = frozenset()  # 時刻をずらしてよい食事
    owed: dict[str, set[str]] = field(default_factory=dict)  # _costs_a_meal の結果
    cleared: list[Assignment] = field(default_factory=list)  # 取り直すために空けた、途中までの食事

    def solve(self) -> None:
        rules = build_hard_constraints(self.schema)
        by_type = lambda type_: {c.params["task_id"]: c.params for c in rules if c.type == type_}
        self.low = {t: p["n"] for t, p in by_type("staff_min").items()}
        self.high = {t: p["n"] for t, p in by_type("staff_max").items()}
        self.level = {t: (p["level"], p["owner_bureau"]) for t, p in by_type("level_fit").items()}
        self.meals = {t: p["slots"] for t, p in by_type("meal").items()}
        self.people = PeopleRules.of(self.ctx, rules)
        self.someone: dict[tuple[str, str], list[AnyOf]] = defaultdict(list)  # (業務, コマ) → 決まり
        for r in self.people.any_of:
            for sid in r.slots:
                self.someone[r.task_id, sid].append(r)
        self.kept = {(a.pid, sid, a.task_id) for a in self.people.always for sid in a.slots}
        self.quotas: dict[tuple[str, str], list[Quota]] = defaultdict(list)
        for q in self.people.quotas:
            for sid in q.slots if q.rule.hardness == "hard" else ():
                self.quotas[q.task_id, sid].append(q)
        # だれか1人でよい決まりがある人と、入れない業務がある人は、同じ局の人と区別する。局の名前に
        # 印を足すだけなので、担当局の人かどうか(belongs)は同じように判定できる
        apart = {p for r in self.people.any_of for p in r.people} | {p for p, _ in self.people.banned}
        # member の決まりは、この時間帯の業務の条件への当てはまり方が同じ人どうしをまとめる
        groups = list(dict.fromkeys(g for sid, xs in member_groups(self.people, self.ctx).items() if sid in self.slots for g in xs))
        tag = {pid: f"#{pid}" if pid in apart else (m := marks(pid, groups)) and f"#{m}" for pid in self.ctx.people}
        self.bureau = {pid: f"{p.bureau}, {tag[pid]}" if tag[pid] else p.bureau for pid, p in self.ctx.people.items()}
        self.apart = {self.bureau[pid]: pid for pid in self.ctx.people if tag[pid]}  # 札 → その札の人(の1人)
        staffed = {t.task_id for t in staffed_tasks(self.ctx, rules)}
        self.open = {sid: set() for sid in self.slots}
        for t in staffed:
            for sid in self.ctx.active_slots(self.ctx.tasks[t]):
                if sid in self.open:
                    self.open[sid].add(t)
        longest = load_config().fatigue.max_consecutive_slots
        self.tired = {pid for pid in self.ctx.workers if max(rest_pattern(self.ctx.day(pid))[0]) > longest}
        self.origin = {cell: self._job(*cell) for cell in self.state}
        choices = self._meal_choices()
        self.fixed = {sid: defaultdict(list) for sid in self.slots}  # コマ → 業務 → 動かさない人
        self.movable: dict[str, dict[str, str]] = {sid: {} for sid in self.slots}  # コマ → 人 → 業務か IDLE
        for sid in self.slots:
            for pid in self.ctx.people:
                now = self._job(pid, sid)
                if now == IDLE and sid in self._costs_a_meal(pid):
                    continue
                if self._can_move(pid, sid, now):
                    self.movable[sid][pid] = now
                elif now in self.open[sid]:
                    self.fixed[sid][now].append(pid)
        # 食事を入れる時刻を選ぶ人がいるときだけ、時間帯をまとめて解く。ほかのコマは独立している
        eaters = self._group(choices)
        joint = {s for e in eaters for span in e.spans for s in span}
        groups = [g for g in [[s for s in self.slots if s in joint],
                              *([s] for s in self.slots if s not in joint)] if g]
        limits: dict[str, tuple[int, int]] = {}
        wanted: set[str] = set()
        plan: Plan = {}
        for group in groups:
            found, arrivals, meals = self._headcounts(group, eaters if set(group) & joint else [])
            limits |= found
            wanted |= arrivals
            plan |= meals
        # 食事に行く人の代わりは、同じ局の人だと人数の増減に表れない。その人の仕事を行き先に足しておく
        wanted |= {self._job(*cell) for cell in plan} - {IDLE} - self.ctx.meals
        # コマごとに解いてから、それを出発点にして、変更のあるコマ全体で変更を減らす。
        # いきなり全体を解くと、時間内に1つも解が見つからないことがある
        eating = set(plan)
        for sid in self.slots:
            plan |= self._people([sid], limits, wanted, eating, plan)
        changed = [sid for sid in self.slots if any(
            plan[pid, sid] != self.origin[pid, sid] for pid in self.movable[sid])]
        if len(changed) > 1:
            try:
                plan |= self._people(changed, limits, wanted, eating, plan)
            except _TimeUp:  # コマごとの解をそのまま使う
                pass
        self._apply(plan)

    def _apply(self, plan: Plan) -> None:
        for (pid, sid), t in plan.items():
            if self._job(pid, sid) != t:
                self.state[pid, sid] = Assignment(
                    person_id=pid, slot_id=sid, task_id=t or None,
                    status=AssignStatus.assigned if t else AssignStatus.unassigned)
        again = {(pid, t) for (pid, _), t in plan.items()}
        for a in self.cleared:  # 入れ直せなかった食事は、残っていた分を元に戻す
            if (a.person_id, a.task_id) not in again and self._job(a.person_id, a.slot_id) == IDLE:
                self.state[a.person_id, a.slot_id] = a

    # ---- いまの状態 ----

    def _job(self, pid: str, sid: str) -> str:
        a = self.state[pid, sid]
        return a.task_id if a.status == AssignStatus.assigned else IDLE

    def _can_move(self, pid: str, sid: str, now: str) -> bool:
        return ((pid, sid) not in self.pinned and (pid, sid) not in self.ctx.unavailable
                and self.state[pid, sid].status not in (AssignStatus.unavailable, AssignStatus.standby)
                # 食事中、業務の時間外、人数が未定の業務、レベルに合わない業務の人は、そのまま残す
                and (pid, sid, now) not in self.kept  # 入れる決まりの人
                and (now == IDLE or (now in self.open[sid] and self._may_join(now, self.bureau[pid], sid))))

    def _may_join(self, t: str, bureau: str, sid: str) -> bool:
        level, owner = self.level.get(t, (1, ""))
        pid = self.apart.get(bureau)
        if pid and not self.people.may_join(pid, sid, t):
            return False
        return level != 3 or belongs(bureau, owner) or (t, pid) in self.people.exempt

    def _costs_a_meal(self, pid: str) -> set[str]:
        """仕事を足すと、いまは要らない食事が要るようになるコマ。要るのは、時間帯の前後まで働く人(H8)。"""
        if pid in self.owed:
            return self.owed[pid]
        order = {sid: i for i, sid in enumerate(self.ctx.slots)}
        run = lambda flags: max((len(list(g)) for x, g in groupby(flags) if x), default=0)
        work = [i for sid, i in order.items() if self._job(pid, sid) not in self.ctx.meals | {IDLE}]
        here = [order[sid] for sid in self.slots]
        out = set()
        for tid, n in self.meals.items():
            window = self.ctx.active_slots(self.ctx.tasks[tid])
            if (run((pid, s) not in self.ctx.unavailable for s in window) < n
                    or run(self._job(pid, s) == tid for s in order) >= n):
                continue
            start, end = order[window[0]], order[window[-1]]
            if not work:  # 食事の前と後の両方に入ると要るようになる。前だけに入れる
                out |= {i for i in here if start <= i <= end or (i > end and here[0] < start)}
            elif work[0] > end:
                out |= {i for i in here if i <= end}
            elif work[-1] < start:
                out |= {i for i in here if i >= start}
        self.owed[pid] = {self.slots[i - here[0]] for i in out}
        return self.owed[pid]

    def _meal_choices(self) -> list[tuple[str, _Eaters]]:
        """食事を入れる時刻を選ぶ人と、その選び方。いまの食事は、選び直すので空ける。"""
        out, chosen = [], set()
        for pid, tid in sorted(self.hungry):
            if choice := self._choose(pid, tid):
                out.append((pid, choice))
                chosen.add(pid)
        # 1人につき1つの食事だけをずらす。入れる決まりの人の食事は、ずらすと決まりを破ることがある
        stay = {(pid, s) for pid, s, _ in self.kept} | {
            (pid, s) for (_, s), qs in self.quotas.items() for q in qs if q.tight(self.ctx, s) for pid in q.who} | {
            (p, s) for r in self.people.any_of for s in r.slots for p in r.people
            if sum((x, s) not in self.ctx.unavailable for x in r.people) == 1}
        for tid in sorted(self.shift & self.meals.keys(), key=lambda t: (len(self._window(t)), t)):
            for pid in sorted({p for s in self._window(tid) for p in self.ctx.members.get((tid, s), ())} - chosen):
                at = [s for s in self.ctx.slots if self._job(pid, s) == tid]
                if any((pid, s) in self.pinned or (pid, s) in stay for s in at):
                    continue
                self._costs_a_meal(pid)  # 食事を空ける前に調べておく。ずらすだけで、なくなりはしないため
                if choice := self._choose(pid, tid, at):
                    out.append((pid, choice))
                    chosen.add(pid)
        return out

    def _window(self, tid: str) -> list[str]:
        return self.ctx.active_slots(self.ctx.tasks[tid])

    def _choose(self, pid: str, tid: str, at: list[str] | None = None) -> _Eaters | None:
        window, n = self._window(tid), self.meals[tid]
        if not set(window) <= set(self.slots):
            return None
        ok = lambda s: self._job(pid, s) == tid or self._can_move(pid, s, self._job(pid, s))
        spans = [window[i:i + n] for i in range(len(window) - n + 1) if all(map(ok, window[i:i + n]))]
        if not spans or (at is not None and (at not in spans or len(spans) == 1)):
            return None
        for s in window:
            if self._job(pid, s) == tid and (pid, s) not in self.pinned:
                self.cleared.append(self.state[pid, s])
                self.state[pid, s] = Assignment(person_id=pid, slot_id=s, status="unassigned")
        return _Eaters([pid], tid, spans, spans.index(at) if at else None)

    def _group(self, choices: list[tuple[str, _Eaters]]) -> list[_Eaters]:
        out: dict[tuple, _Eaters] = {}
        for pid, e in choices:
            free = tuple(s for s in self._window(e.task_id) if pid in self.movable[s])
            key = (pid,) if e.now is None else (self.bureau[pid], free, e.now, tuple(s[0] for s in e.spans))
            if (key, e.task_id) in out:
                out[key, e.task_id].people.append(pid)
            else:
                out[key, e.task_id] = e
        return list(out.values())

    # ---- 両方の段階で使う制約 ----

    def _rules(self, cp: cp_model.CpModel, goals: _Goals, t: str, sid: str, others, owners,
               named: list[tuple[str, cp_model.IntVar]]) -> None:
        """業務 t のコマ sid の人数を制約する。others と owners は、動かせる人のうち担当局以外と担当局の人数。

        named は、区別している人(の札)ごとの、入る人数。
        """
        level, owner = self.level.get(t, (1, ""))
        fixed = self.fixed[sid][t]
        inside = sum(belongs(self.bureau[p], owner) for p in fixed)
        n = len(fixed) + others + owners
        before = self.old.members.get((t, sid), ())
        now, was = len(self.ctx.members.get((t, sid), ())), len(before)
        low, high = self.low.get(t, 0), self.high.get(t)
        if any((p, sid) in self.pinned for p in fixed):
            cp.add(n >= (now if high is None else min(now, high)))
        self._keep_count(cp, goals, n, low, high, was, now)
        for q in self.quotas.get((t, sid), ()):
            at = lambda ctx: len(q.present(ctx, sid))
            eating = at(self.ctx) - len(q.who & self.ctx.members.get((t, sid), set()))
            there = sum(p in q.who for p in fixed) + eating + sum(v for p, v in named if p in q.who)
            self._keep_count(cp, goals, there, q.low, q.high, at(self.old), at(self.ctx))
        led = lambda members: not members or any(belongs(self.bureau[p], owner) for p in members)
        led_now = led(self.ctx.members.get((t, sid), ()))
        if level == 2 and (led_now or led(before)):
            present, alone = cp.new_bool_var(""), cp.new_bool_var("")
            cp.add(inside + owners >= present)
            cp.add(len(fixed) - inside + others <= len(self.bureau) * (present + alone))
            if led_now:
                cp.add(alone == 0)
            else:
                goals.violations.append(alone)
        for r in self.someone.get((t, sid), ()):
            here = [p for p in r.people if (p, sid) not in self.ctx.unavailable]
            if len(here) == 1 and self._job(here[0], sid) in self.ctx.meals:  # 1人だけなら、食事中はいなくてよい
                continue
            met = lambda members: bool(set(here) & set(members))
            if met(fixed) or not (met(before) or met(self.ctx.members.get((t, sid), ()))):
                continue
            there = sum(v for p, v in named if p in here)
            if met(self.ctx.members.get((t, sid), ())):
                cp.add(there >= 1)
            else:
                lost = cp.new_bool_var("")
                cp.add(there + lost >= 1)
                goals.violations.append(lost)
        if target := self.ctx.tasks[t].opt_staff:
            below = cp.new_int_var(0, target, "")
            cp.add(below >= target - n)
            goals.costs.append(BELOW_TARGET * below)

    @staticmethod
    def _keep_count(cp: cp_model.CpModel, goals: _Goals, n, low: int, high: int | None, was: int, now: int) -> None:
        """人数 n を low 以上 high 以下に近づける。was は直す前、now は直した表の人数。

        直す前からあった分(allowed)は違反に数えない。直した表(most)より悪くもしない。
        """
        allowed, most = max(0, low - was), max(0, low - now)
        if most <= allowed:
            cp.add(n >= low - most)
        else:
            short, lack = cp.new_bool_var(""), cp.new_int_var(0, most - allowed, "")
            cp.add(n + lack >= low - allowed)
            cp.add(lack <= most * short)
            goals.violations.append(short)
            goals.missing.append(lack)
        if high is not None:
            allowed, most = max(high, was), max(high, now)
            if most <= allowed:
                cp.add(n <= most)
            else:
                over = cp.new_bool_var("")
                cp.add(n <= allowed + (most - allowed) * over)
                goals.violations.append(over)

    # ---- 1. 人数 ----

    def _eat(self, cp: cp_model.CpModel, goals: _Goals, eaters: list[_Eaters]) -> tuple[list, dict]:
        """(eaters と同じ並びで、開始ごとの人数, (局, コマ) → 食事に行く人数) の変数を返す。"""
        begin, away, each = [], defaultdict(list), defaultdict(list)
        for e in eaters:
            n, first = len(e.people), e.people[0]
            row = [cp.new_int_var(0, n, "") for _ in e.spans]
            begin.append(row)
            if e.now is None:
                none = cp.new_bool_var("")
                goals.violations.append(MEAL_FIRST * none)
                cp.add(sum(row) + none == 1)
            else:
                cp.add(sum(row) == n)
                goals.costs.append(SHIFT_MEAL * (n - row[e.now]))
            for i, (v, span) in enumerate(zip(row, e.spans)):
                if e.now is not None:
                    cp.add_hint(v, n if i == e.now else 0)
                for s in span:
                    if first in self.movable[s]:
                        away[self.bureau[first], s].append(v)
                    if e.now is None:
                        each[first, s].append(v)
        for xs in each.values():  # 2つの食事がなくなった人も、同じコマに両方は入れない
            cp.add_at_most_one(xs)
        return begin, away

    def _seat(self, eaters: list[_Eaters], counts: list[list[int]]) -> Plan:
        """開始ごとの人数から、誰がいつ食べるかを決める。その時刻に仕事のない人から動かす。"""
        plan: Plan = {}
        for e, row in zip(eaters, counts):
            rest = list(e.people)
            for i, span in enumerate(e.spans):
                if i == e.now:
                    continue
                rest.sort(key=lambda p: (sum(self._job(p, s) != IDLE for s in span), p))
                for pid in rest[:row[i]]:
                    plan |= {(pid, s): e.task_id for s in span}
                rest = rest[row[i]:]
            if e.now is not None:
                plan |= {(pid, s): e.task_id for pid in rest for s in e.spans[e.now]}
        return plan

    def _headcounts(self, group: list[str],
                    eaters: list[_Eaters]) -> tuple[dict[str, tuple[int, int]], set[str], Plan]:
        """(コマ → (違反の数, 足りない人数), 人を足した業務, 食事)"""
        cp, goals = cp_model.CpModel(), _Goals()
        parts: dict[str, _Goals] = {}
        begin, eating = self._eat(cp, goals, eaters)
        arrivals: dict[str, list] = defaultdict(list)
        for sid in group:
            parts[sid] = part = _Goals(costs=goals.costs)
            people = self.movable[sid]
            size = Counter(self.bureau[p] for p in people)
            now = Counter((t, self.bureau[p]) for p, t in people.items())
            resting = Counter(self.bureau[p] for p, t in people.items()
                              if t == IDLE and self.state[p, sid].status == AssignStatus.break_)
            count: dict[tuple[str, str], cp_model.IntVar] = {}
            for t in sorted(self.open[sid]):
                row = {b: cp.new_int_var(0, n, "") for b, n in sorted(size.items()) if self._may_join(t, b, sid)}
                owner = self.level.get(t, (1, ""))[1]
                self._rules(cp, part, t, sid, sum(v for b, v in row.items() if not belongs(b, owner)),
                            sum(v for b, v in row.items() if belongs(b, owner)),
                            [(self.apart[b], v) for b, v in row.items() if b in self.apart])
                for b, v in row.items():
                    count[t, b] = v
                    cp.add_hint(v, now[t, b])
                    more = cp.new_int_var(0, size[b], "")
                    cp.add(more >= v - now[t, b])
                    goals.costs.append(MOVE * more)
                    arrivals[t].append(more)
            for b, n in size.items():
                working = sum(v for (_, x), v in count.items() if x == b)
                away = sum(eating.get((b, sid), ()))
                cp.add(working + away <= n)
                woken = cp.new_int_var(0, resting[b], "")  # 空いている人では足りず、休憩から出る人
                cp.add(woken >= working + away - (n - resting[b]))
                goals.costs.append(FROM_BREAK * woken)
            goals.violations += part.violations
            goals.missing += part.missing
        solver, status = self._minimize(cp, goals)
        self.result.proven &= status[0] == cp_model.OPTIMAL
        total = lambda xs: round(solver.value(sum(xs)))
        return ({sid: (total(p.violations), total(p.missing)) for sid, p in parts.items()},
                {t for t, xs in arrivals.items() if any(solver.value(x) for x in xs)},
                self._seat(eaters, [[solver.value(v) for v in row] for row in begin]))

    # ---- 2. 誰を動かすか ----

    def _people(self, slots: list[str], limits: dict[str, tuple[int, int]], wanted: set[str],
                eating: set[Cell], plan: Plan) -> Plan:
        """slots の予定を返す。plan は決まっている分。slots の分は、探し始める場所として使う。"""
        moved = {pid for (pid, sid), t in plan.items()
                 if (sid not in slots or (pid, sid) in eating) and t != self.origin[pid, sid]}
        cp, goals = cp_model.CpModel(), _Goals()
        order = list(self.ctx.slots)
        x: dict[tuple[str, str, str], cp_model.IntVar] = {}  # (人, コマ, 業務か IDLE)
        touched: dict[str, cp_model.IntVar] = {}
        for sid in slots:
            part = _Goals(costs=goals.costs)
            targets = wanted & self.open[sid]
            joined: dict[str, list[tuple[str, cp_model.IntVar]]] = defaultdict(list)
            previous = order[order.index(sid) - 1] if order.index(sid) else None
            for pid, now in self.movable[sid].items():
                if (pid, sid) in eating:
                    continue
                xs = {t: cp.new_bool_var("") for t in sorted(
                    {now, IDLE} | {t for t in targets if self._may_join(t, self.bureau[pid], sid)})}
                cp.add_exactly_one(xs.values())
                if pid not in touched:
                    touched[pid] = cp.new_bool_var("")
                    goals.costs.append(NEW_PERSON * (pid not in moved) * touched[pid])
                cp.add(1 - xs[now] <= touched[pid])
                resting = self.state[pid, sid].status == AssignStatus.break_
                for t, v in xs.items():
                    x[pid, sid, t] = v
                    cp.add_hint(v, t == plan.get((pid, sid), now))
                    if t:
                        joined[t].append((pid, v))
                    if t == now:
                        continue
                    goals.costs.append((MOVE + (FROM_BREAK * resting + TIRED * (pid in self.tired and now == IDLE)
                                                if t else 0)) * v)
                    if t:  # 前のコマから続いていなければ、新しい仕事が始まる
                        cont = x.get((pid, previous, t))
                        if cont is None:
                            cont = int(previous is not None
                                       and plan.get((pid, previous), self._job(pid, previous)) == t)
                        begins = cp.new_bool_var("")
                        cp.add(begins >= v - cont)
                        goals.costs.append(NEW_STINT * begins)
            for t in sorted(self.open[sid]):
                owner = self.level.get(t, (1, ""))[1]
                self._rules(cp, part, t, sid, sum(v for p, v in joined[t] if not belongs(self.bureau[p], owner)),
                            sum(v for p, v in joined[t] if belongs(self.bureau[p], owner)), joined[t])
            cp.add(sum(part.violations) <= limits[sid][0])
            cp.add(sum(part.missing) <= limits[sid][1])
        solver, _ = self._minimize(cp, goals)
        return {(pid, sid): t for (pid, sid, t), v in x.items() if solver.value(v)}

    def _minimize(self, cp: cp_model.CpModel, goals: _Goals) -> tuple[cp_model.CpSolver, list]:
        """違反 → 足りない人数 → 費用の順に最小にする。(最後の解, 各段階の状態)"""
        statuses, best = [], None
        variables = [cp.get_int_var_from_proto_index(i) for i in range(len(cp.proto.variables))]
        for goal in (goals.violations, goals.missing, goals.costs):
            if not goal and best:
                continue
            solver = cp_model.CpSolver()
            solver.parameters.num_workers = 1
            # 実時間ではなく計算量で打ち切る。混み具合で結果が変わらないようにするため
            solver.parameters.max_deterministic_time = self.time_limit
            cp.minimize(sum(goal))
            status = solver.solve(cp)
            statuses.append(status)
            self.result.seconds += solver.wall_time
            if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                best = solver
            elif status != cp_model.UNKNOWN:
                raise RuntimeError(f"{self.slots[0]}: 解が見つからない({solver.status_name(status)})")
            elif best is None:
                raise _TimeUp
            if goal:
                cp.add(sum(goal) <= round(best.value(sum(goal))))
            cp.clear_hints()
            for v in variables:
                cp.add_hint(v, best.value(v))
        return best, statuses
