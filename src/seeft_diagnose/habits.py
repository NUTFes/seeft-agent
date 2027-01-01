"""過去のシフトから、書かれていない人選の決まりの候補を探す。

「会電対応に入った人の9割が会場電力部門」のように、入った人が特定の部門や資格に、偶然とは思えないほど
偏っている業務を挙げる。決まりかどうかは分からないので、委員に聞く。過去のシフトが正しいとは限らない。

偏りは3通りで見る。
- 入った人の全体が偏る(〇〇部門だけ、の候補)
- 担当局から入った人が偏り、どの時間にも1人はいる(〇〇部門が1人以上、の候補。ほかの局から応援が入る業務)
- 4人以下の部門が、ほぼずっと全員そろって入っている(「ビンゴアプリ監視」の Bingo 部門2人)。
  人数が少ないと、偶然の確率だけでは見分けられないため

性別は調べない。偏っていても、本人の役割や希望の結果であることが多く、決まりの候補として聞くのは適切でないため。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from math import comb

from seeft_eval.context import EvalContext
from seeft_eval.member_rules import GRADES, departments, dept_key, matches, who_text
from seeft_normalize.schema import IntermediateSchema, Person, Task, belongs
from seeft_normalize.source import name_key

MIN_PEOPLE = 3     # 当てはまる人が、これより少なければ見ない
ONLY_SHARE = 0.7   # 入った人(のべ)の7割以上なら「だけ」の候補
OWNER_SHARE = 0.8  # 担当局から入った人の8割以上なら「1人以上」の候補
CHANCE = 1e-3      # くじ引きで選んだときに、これだけ偏る確率の上限
SMALL = 4          # 少人数の部門とみなす人数
SMALL_SHARE, SMALL_TOGETHER, SMALL_CHANCE = 0.6, 0.8, 1e-2  # 業務に占める割合、全員がそろう時間の割合、確率
GRADUATES = sorted(g for g in GRADES if g[6] in "MD")


@dataclass
class Habit:
    task: Task
    who: list[str]
    source: str      # 「45th 1日目」など
    share: float     # のべ(人 × コマ)の割合。only でなければ、担当局から入った人の中での割合
    matched: int     # 当てはまる人の数
    people: int      # 入った人の数(only でなければ、担当局から入った人)
    only: bool
    chance: float

    def fact(self) -> str:
        return (f"{self.source}の実際のシフトでは、{'' if self.only else '担当局から'}入った{self.people}人のうち"
                f"{self.matched}人が{who_text(self.who)}(時間で数えると{self.share:.0%})")


def _chance(k: int, n: int, good: int, total: int) -> float:
    """total 人のうち good 人が当てはまるとき、n 人をくじ引きで選んで k 人以上が当てはまる確率。"""
    return sum(comb(good, i) * comb(total - good, n - i) for i in range(k, min(n, good) + 1)) / comb(total, n)


def _terms(people: list[Person]) -> list[list[str]]:
    names: dict[str, str] = {}
    for p in people:
        for d in departments(p):  # 「Sweet Photato Contest」は、空白で分けた名前より先に出てくる
            names.setdefault(dept_key(d), d)
    return [[f"dept:{d}"] for d in names.values()] + [["car"], ["health_check"], ["rookie"], ["role:部門長"], GRADUATES]


def _name(t: Task) -> str:
    """年や日で違う「(2日目)」のような末尾を除いた業務名。"""
    return re.sub(r"[((][^()()]*[))]$", "", name_key(t.name)).casefold()


def _this_year(who: list[str], schema: IntermediateSchema) -> list[str]:
    """過去の部門名を、今の名簿での書き方に直す。その部門の人がいなければ空。"""
    now = {dept_key(d): d for p in schema.people for d in departments(p)}
    return [f"dept:{now[k]}" if w.startswith("dept:") else w for w in who
            if not w.startswith("dept:") or (k := dept_key(w[5:])) in now]


def collect_habits(schema: IntermediateSchema, pasts: Iterable[IntermediateSchema]
                   ) -> list[tuple[Task, list[tuple[list[str], list[Habit]]]]]:
    """今の業務ごとに、(今の名簿での条件, 根拠) を、根拠の多い順に並べて返す。pasts に schema 自身を含めてよい。"""
    names: dict[str, list[Task]] = defaultdict(list)
    for t in schema.tasks:
        names[_name(t)].append(t)
    found: dict[str, dict[tuple, list[Habit]]] = defaultdict(lambda: defaultdict(list))
    for past in pasts:
        for h in find_habits(past):
            # 別の年や日のものは、同じ名前の業務がちょうど1つあるときだけ当てはめる
            now = [h.task] if past is schema else names[_name(h.task)]
            if len(now) == 1:
                key = tuple(dept_key(w[5:]) if w.startswith("dept:") else w for w in h.who)
                found[now[0].task_id][key].append(h)
    return [(t, [(_this_year(hs[0].who, schema), hs) for hs in
                 sorted(found[t.task_id].values(), key=lambda hs: (-len(hs), min(h.chance for h in hs)))])
            for t in schema.tasks if t.task_id in found]


def find_habits(schema: IntermediateSchema) -> list[Habit]:
    """schema.assignments を過去のシフトとみなす。1つの業務に、偶然では起きにくい順に並べて返す。"""
    ctx = EvalContext(schema, schema.assignments)
    scope = schema.meta.get("scope", {})
    source = " ".join(x for x in (schema.meta.get("source"), scope.get("day")) if x) or "過去"
    hours: dict[str, Counter[str]] = {}
    for (tid, _), members in ctx.members.items():
        hours.setdefault(tid, Counter()).update(members)
    out = []
    for tid, load in sorted(hours.items()):
        t = ctx.tasks.get(tid)
        if t is None or tid in ctx.meals or t.name in ctx.status_words:
            continue
        owned = bool(t.owner_bureau) and not t.is_cross_bureau
        inside = lambda p: owned and belongs(p.bureau, t.owner_bureau)
        # 誰でも入れる業務は全員から、担当局だけの業務は担当局の人から選んだとみなす
        views = [(True, list(load), [p for p in schema.people
                                     if t.level != 3 or not owned or inside(p) or p.person_id in load])]
        if owned and t.level != 3:
            views.append((False, [p for p in load if inside(ctx.people[p])], [p for p in schema.people if inside(p)]))
        found: dict[frozenset, Habit] = {}
        for who in _terms([ctx.people[p] for p in load]):
            fits = {p.person_id for p in schema.people if matches(p, who, t.owner_bureau)}
            by_slot = [m for (x, _), m in ctx.members.items() if x == tid]
            for only, placed, pool in views:
                there = [p for p in placed if p in fits]
                if len(there) < 2:
                    continue
                share = sum(load[p] for p in there) / sum(load[p] for p in placed)
                chance = _chance(len(there), len(placed), sum(p.person_id in fits for p in pool), len(pool))
                usual = (len(there) >= MIN_PEOPLE and share >= (ONLY_SHARE if only else OWNER_SHARE)
                         and chance <= CHANCE and (only or all(m & fits for m in by_slot)))
                small = (only and who[0].startswith("dept:") and len(fits) <= SMALL and share >= SMALL_SHARE
                         and chance <= SMALL_CHANCE
                         and sum(fits <= m for m in by_slot) >= SMALL_TOGETHER * len(by_slot))
                if usual or small:
                    # 同じ人たちを指す条件(空白で分かれた部門名など)は、1つにまとめる
                    found.setdefault(frozenset(fits), Habit(t, who, source, share, len(there), len(placed), only, chance))
                    break
        out += sorted(found.values(), key=lambda h: h.chance)
    return out
