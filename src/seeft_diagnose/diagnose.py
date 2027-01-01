"""ルールの診断。見つけた点を、担当者に聞く質問の形で返す。

    uv run python -m seeft_diagnose.diagnose 中間スキーマJSON
        [--sheet 質問票.xlsx] [--answers 記入済み.xlsx ...] [--fixes 修正JSON] [--past] [--habits [過去の中間スキーマJSON ...]]
        [--out 診断.md] [--save-schema 反映後のJSON]

種類
- contradiction 矛盾:   誰がどう組んでも最低人数を満たせない。計算で証明できる
- missing       記入漏れ: 判定に必要な値がない、または値どうしが食い違う
- people        人の決まり: 誰を入れるかの決まり(特定の人、部門・車など)が、不在や別の決まりとぶつかる
- tight         余裕なし: 満たせるが、ほぼ全員が働き続けるので休憩を取れない
- habit         暗黙の決まり: 過去のシフトで、入った人が特定の部門や資格に偏っている(--habits のときだけ)
- past_gap      実績との差: 過去の実際の配置が最低人数を大きく下回る(--past のときだけ)

見つけられないもの: 矛盾のない誤り。3人で足りる業務に「8人」とあっても、人が余っていれば
矛盾にならない。past_gap はその手がかりになるが、過去の配置が正しかったとは限らない。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from statistics import median

from pydantic import BaseModel, Field

from seeft_eval.context import EvalContext
from seeft_eval.config import load_config
from seeft_eval.member_rules import blank, matches, who_text
from seeft_eval.people_rules import PeopleRules
from seeft_normalize.schema import IntermediateSchema, Task, belongs
from seeft_normalize.slots import N_SLOTS, _index_to_time
from seeft_normalize.source import clean

from .capacity import ALL, Capacity, ranges
from .fixes import apply_fixes, last_answers, load_fixes
from .habits import collect_habits

TIGHT_RATIO = 0.9   # 出勤可能な人の9割以上が必要なら「余裕なし」
TIGHT_SLOTS = 8     # それが2時間以上続くとき
MEAL_WINDOW = 12    # 食事の時間帯が3時間を超えたら、書き間違いを疑う
PAST_RATIO = 0.7    # 過去の配置の中央値が、最低人数の7割以下なら聞く
KINDS = {"contradiction": "矛盾", "missing": "記入漏れ", "people": "人の決まり", "habit": "暗黙の決まり?", "tight": "余裕なし",
         "past_gap": "実績との差"}


class Finding(BaseModel):
    kind: str
    ask: str                  # 聞く相手(局)
    title: str
    facts: list[str]          # 計算の根拠
    question: str
    options: list[str] = Field(default_factory=list)  # 直し方の候補と、その効果
    task_ids: list[str] = Field(default_factory=list)
    slots: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)  # 答えてほしい Task の項目
    shortage: str = ""        # 矛盾だけ。いつ・誰が・何名足りないかを1文で書いたもの
    who: list[str] = Field(default_factory=list)  # 暗黙の決まりだけ。どんな人か(member_rules.py の条件)
    size: int = 0             # 並べ替え用。矛盾では不足の合計(人 × コマ)


def _time(i: int) -> str:
    return "24:00" if i >= N_SLOTS else _index_to_time(i)


def _span(r: range) -> str:
    return f"{_time(r.start)}〜{_time(r.stop)}"


def _label(t: Task) -> str:
    return f"{t.name}({t.task_id})"


def _timeline(r: range, lack: list[int]) -> str:
    """不足人数が同じ区間をまとめて並べる。"""
    parts, start = [], r.start
    for i in range(r.start + 1, r.stop + 1):
        if i == r.stop or lack[i] != lack[start]:
            parts.append(f"{_span(range(start, i))} {lack[start]}名")
            start = i
    return "、".join(parts)


def _shortage(cap: Capacity, group: str, r: range, lack: list[int]) -> str:
    """不足の幅と、一番足りない時間帯。区間の全部で最大の人数が足りないと読ませない。"""
    low, high = min(lack[i] for i in r), max(lack[i] for i in r)
    worst = [range(r.start + x.start, r.start + x.stop) for x in ranges([lack[i] == high for i in r])]
    at = worst[0].start
    who = "全局の人を合わせても" if group == ALL else f"{group}の人が"
    return (f"{_span(r)} {who}" + (f"{low}〜{high}名足りない。一番足りないのは "
                                   f"{'、'.join(map(_span, worst))} の{high}名" if low < high
                                   else f"{high}名足りない")
            + f"({_time(at)} は、必要{cap.need(group)[at]}名に対し、出勤できるのは{cap.have[group][at]}名)。")


def _options(cap: Capacity, group: str, r: range, lack: list[int]) -> list[str]:
    """1か所だけ直したときに解消するコマ数が多い順に、直し方を3つまで挙げる。"""
    slack = [h - n for h, n in zip(cap.have[ALL], cap.need(ALL))]
    found = []  # (解消するコマ数, 動かす人数, 説明)
    for tid, t in cap.tasks.items():
        here = [i for i in r if i in cap.active[tid]]
        use = cap.demand(group, t)
        if not here or not use:
            continue
        if use > 1 and (group == ALL or t.level == 3):
            # 最低人数を下げる。1人は残す
            solved = [i for i in here if lack[i] <= use - 1]
            if solved:
                cut = max(lack[i] for i in solved)
                found.append((len(solved), cut, f"{_label(t)}の最低人数を {t.min_staff}名 → "
                                                f"{t.min_staff - cut}名 にする"))
        if group != ALL and t.level == 3 and use > 1:
            # 担当局1人の同席でよいことにして、他局の応援を入れる
            solved = [i for i in here if lack[i] <= use - 1 and slack[i] >= 0]
            if solved:
                found.append((len(solved), max(lack[i] for i in solved),
                              f"{_label(t)}をレベル2にして、他局の応援を入れる"))
    found.sort(key=lambda x: (-x[0], x[1], x[2]))
    out = [f"{text}({len(r)}コマ中 {n}コマが解消)" for n, _, text in found[:3]]
    if not found or found[0][0] < len(r):
        out.append(f"1か所の修正だけでは全部は解消しない。複数の業務で、"
                   f"合わせて最大{max(lack[i] for i in r)}名分を減らすか移す必要がある")
    return out


def _contradictions(cap: Capacity) -> list[Finding]:
    out = []
    for group in cap.have:
        need, have, lack = cap.need(group), cap.have[group], cap.lack(group)
        for r in ranges([x > 0 for x in lack]):
            peak = max(r, key=lambda i: lack[i])
            involved = sorted(
                ((cap.demand(group, t), t) for tid, t in cap.tasks.items()
                 if cap.demand(group, t) and cap.active[tid] & set(r)),
                key=lambda x: (-x[0], x[1].task_id))
            who = "全局の人を合わせても" if group == ALL else f"{group}の人が"
            out.append(Finding(
                kind="contradiction", ask=group,
                title=f"{_span(r)} {who}最大{lack[peak]}名足りない",
                facts=["時間ごとの不足: " + _timeline(r, lack),
                       f"最も厳しい {_time(peak)} は、必要 {need[peak]}名に対して"
                       f"出勤できるのは {have[peak]}名"]
                + ["必要な人数の内訳: " + "、".join(f"{_label(t)} {n}名" for n, t in involved[:8])
                   + (f"、ほか{len(involved) - 8}件" if len(involved) > 8 else "")],
                question="この時間の最低人数は、すべて本当に必要ですか？"
                         "減らせる業務、他局に頼める業務、時間をずらせる業務はありますか？",
                options=_options(cap, group, r, lack),
                task_ids=[t.task_id for _, t in involved], slots=[cap.slots[i] for i in r],
                shortage=_shortage(cap, group, r, lack), size=sum(lack[i] for i in r)))
    return out


def _meals(schema: IntermediateSchema) -> list[Finding]:
    """食事の登録。人数の欄は使わず、出勤者全員が取るとみなすので、それでよいかを聞く。"""
    ctx = EvalContext(schema, [])
    answers = last_answers(schema)
    out = []
    for t in schema.tasks:
        if not schema.is_meal(t) or t.max_staff == 0 or answers.get(t.task_id) == {}:
            continue
        n, need, facts = len(ctx.active_slots(t)), schema.meal_slots(t), []
        if not n:
            facts.append("開始か終了の時刻が空欄か、逆になっている。このままだと、誰にも食事の時間がない")
        elif n > MEAL_WINDOW:
            facts.append(f"食事の時間帯が{t.start_time}〜{t.end_time}の{n / 4:g}時間ある。"
                         "書き間違いではないか。このままだと、この間のいつ食べてもよいとみなす")
        elif n < need:
            facts.append(f"食事の時間帯({n * 15}分)が、1人分の長さ({need * 15}分)より短い。"
                         "このままだと、誰にも食事の時間がない")
        elif n < 2 * need:
            facts.append(f"食事の時間帯が{n * 15}分、1人分が{need * 15}分なので、交代で食べられない。"
                         "その間はほとんどの業務が止まる")
        if t.task_id not in answers:
            facts.append(f"人数の欄(最大{'空欄' if t.max_staff is None else f'{t.max_staff}名'})は使わず、"
                         f"この時間帯に出勤している人全員が、1人{need * 15}分ずつ取るとみなす")
        if facts:
            out.append(Finding(
                kind="missing", ask=t.owner_bureau or ALL, title=_label(t), facts=facts,
                question="これでよければ「今のままでよい」、時間帯や1人分の長さが違えば正しい値、"
                         "この食事がなければ「この業務はやらない」と答えてください。",
                task_ids=[t.task_id], fields=["start_time", "end_time", "meal_slots"],
                size=len(facts)))
    return out


def _missing(schema: IntermediateSchema, cap: Capacity) -> list[Finding]:
    out = _meals(schema)
    bureaus = schema.bureaus
    answers = last_answers(schema)
    for t in cap.tasks.values():
        # 「今のままでよい」と確認済みか、やらないことになった業務は、もう聞かない。
        # 人数が未定のときの「今のままでよい」は、何人か分からないままなので聞き直す
        undecided = schema.is_undecided(t)
        if (answers.get(t.task_id) == {} and not undecided) or t.max_staff == 0:
            continue
        question = "正しい値を教えてください。"
        facts, fields = [], []
        if not t.start_time or not t.end_time:
            facts.append("開始時刻か終了時刻が空欄。このままだと、誰も割り当てられない")
        elif t.start_time >= t.end_time:
            facts.append(f"終了({t.end_time})が開始({t.start_time})以前になっている")
        elif not cap.active[t.task_id]:
            facts.append(f"{t.start_time}〜{t.end_time} に当てはまるコマがない")
        if facts:
            fields += ["start_time", "end_time"]
        staff = len(facts)
        if undecided:
            facts.append((f"人数の欄に「{t.staff_word}」とあり、何名必要か分からない" if t.staff_word
                          else "人数が空欄") + "。このままだと、誰も割り当てない")
            question = ("何名必要か、最低人数か適性人数に書いてください。"
                        "人を割り当てなくてよければ「この業務はやらない」と答えてください。")
        elif t.staff_from_past:
            facts.append(f"人数が空欄なので、{t.past_staff.source}の実績の{t.opt_staff}名を、仮の適性人数にしている")
            question = "これでよければ「今のままでよい」、違えば正しい値を答えてください。"
        elif t.min_staff is None:
            facts.append("最低人数が空欄。このままだと、0名でも違反にならない")
        elif (staffs := [n for n in (t.min_staff, t.opt_staff, t.max_staff) if n is not None]) != sorted(staffs):
            show = lambda n: "空欄" if n is None else n
            facts.append(f"人数の大小が逆(最低{t.min_staff}・適性{show(t.opt_staff)}・最大{show(t.max_staff)})")
        if fixed := t.staff_raw.get("fixed"):
            low, opt, high = fixed["from"]
            facts.append(f"元の表で人数の大小が逆だった(最低{low}・適性{opt}・最大{high})ので、"
                         f"最低{fixed['to'][0]}・最大{fixed['to'][2]} とみなしている")
        if t.past_staff and (undecided or t.staff_from_past):
            facts.append(str(t.past_staff))
        if len(facts) > staff:
            fields += ["min_staff", "opt_staff", "max_staff"]
        if not t.owner_bureau or (t.owner_bureau not in bureaus and not t.is_cross_bureau):
            fields.append("owner_bureau")
        if not t.owner_bureau:
            facts.append("管轄局が空欄")
        elif t.owner_bureau not in bureaus and not t.is_cross_bureau:
            facts.append(f"管轄局「{t.owner_bureau}」が名簿にない")
        if t.level is None:
            fields.append("level")
            facts.append("レベルが空欄。このままだと、誰でもできる業務として扱う")
        if undecided and set(fields) - {"min_staff", "opt_staff", "max_staff"}:
            question += "ほかの空欄も埋めてください。"
        if facts:
            out.append(Finding(kind="missing", ask=t.owner_bureau or ALL, title=_label(t),
                               facts=facts, question=question,
                               task_ids=[t.task_id], fields=fields, size=len(facts)))
    known = {a.person_id for a in schema.availability}
    if lost := [p.person_id for p in schema.people if p.person_id not in known]:
        out.append(Finding(kind="missing", ask=ALL, title=f"希望データがない人が{len(lost)}名いる",
                           facts=["ID: " + "、".join(lost), "このままだと、全時間帯で出勤可とみなす"],
                           question="希望を再提出してもらえますか？", size=len(lost)))
    return out


def _people(schema: IntermediateSchema) -> list[Finding]:
    """誰を入れるかの決まりのうち、そのままでは守れないものと、例外として扱うもの。"""
    ctx = EvalContext(schema, [])
    rules, index = PeopleRules.of(ctx, schema.constraints), {s: i for i, s in enumerate(ctx.slots)}
    who = lambda pid: f"{ctx.people[pid].name}({ctx.people[pid].bureau})"
    facts: dict[str, list[str]] = defaultdict(list)

    def when(slots: Iterable[str]) -> str:
        at = {index[s] for s in slots}
        return "、".join(_span(r) for r in ranges([i in at for i in range(len(index))]))

    for n, a in enumerate(rules.always):
        if a.absent:
            facts[a.task_id].append(f"{who(a.pid)}を入れる決まりだが、{when(a.absent)}は不在"
                                    + ("" if a.slots else "で、一度も入れない"))
        if banned := [s for s in a.slots if not rules.may_join(a.pid, s, a.task_id)]:
            facts[a.task_id].append(f"{who(a.pid)}を入れる決まりと、入れない決まりの両方がある({when(banned)})")
        for b in rules.always[n + 1:]:
            both = set(a.slots) & set(b.slots) if a.pid == b.pid and a.task_id != b.task_id else set()
            if len(both) > a.leave + b.leave:
                for x, y in ((a, b), (b, a)):
                    facts[x.task_id].append(f"{who(a.pid)}は、{when(both)}に「{ctx.tasks[y.task_id].name}」にも入る決まりがある")
    for r in rules.any_of:
        if r.absent:
            facts[r.task_id].append(f"{'・'.join(map(who, r.people))}のだれかを入れる決まりだが、{when(r.absent)}は全員不在")
    named = Counter((a.task_id, s) for a in rules.always if not a.leave for s in a.slots)
    for tid in sorted({t for t, _ in named}):
        most, n = ctx.tasks[tid].max_staff, max(k for (t, _), k in named.items() if t == tid)
        if most is not None and n > most:
            facts[tid].append(f"最大{most}名に対し、入れる決まりの人が{n}名いる")
    for tid, pid in sorted(rules.invited):
        t = ctx.tasks[tid]
        if t.level == 3 and t.owner_bureau and not t.is_cross_bureau and not belongs(ctx.people[pid].bureau, t.owner_bureau):
            facts[tid].append(f"{t.owner_bureau}の人だけの業務だが、{who(pid)}が指名されている。例外として入れる")
    _members(ctx, rules, facts, when)
    answers = last_answers(schema)
    return [Finding(kind="people", ask=ctx.tasks[tid].owner_bureau or ALL, title=_label(ctx.tasks[tid]),
                    facts=list(dict.fromkeys(xs)), task_ids=[tid], size=len(xs),
                    question="このままでよければ「今のままでよい」と答えてください。違えば、誰をいつ入れるかをメモに書いてください。")
            for tid, xs in facts.items() if answers.get(tid) != {}]


def _members(ctx: EvalContext, rules: PeopleRules, facts: dict[str, list[str]], when) -> None:
    """部門・車などの決まりについて、facts(業務 → 分かったこと)に足す。"""
    long = load_config().fatigue.max_consecutive_slots
    elsewhere = defaultdict(dict)  # (人, コマ) → 指名されている業務
    for a in rules.always:
        if a.rule.hardness == "hard":
            for s in a.slots:
                elsewhere[a.pid, s][a.task_id] = None

    def can(pid: str, tid: str, sid: str) -> bool:
        t = ctx.tasks[tid]
        return (pid, sid) not in ctx.unavailable and not elsewhere[pid, sid].keys() - {tid} and rules.may_join(pid, sid, tid) and (
            t.level != 3 or not t.owner_bureau or t.is_cross_bureau or belongs(ctx.people[pid].bureau, t.owner_bureau)
            or (tid, pid) in rules.exempt)

    def lacking(c, slots: Iterable[str], need: int, people: Iterable[str], rule: str) -> None:
        t = ctx.tasks[c.params["task_id"]]
        have = {s: sum(can(p, t.task_id, s) for p in people) for s in slots}
        if short := [s for s, n in have.items() if n < need]:
            busy = {(p, x) for p in people if matches(ctx.people[p], c.params["who"], t.owner_bureau)
                    for s in short for x in elsewhere[p, s].keys() - {t.task_id}}
            unknown = sum(blank(p, c.params["who"]) for p in ctx.people.values())
            facts[t.task_id].append(
                f"{rule}だが、入れるのは最少{min(have.values())}人({when(short)})"
                + "".join(f"。{ctx.people[p].name}({ctx.people[p].bureau})は、同じ時間に「{ctx.tasks[x].name}」に指名されている"
                          for p, x in sorted(busy))
                + (f"。名簿の欄が空欄で、当てはまるか分からない人が{unknown}人いる" if unknown else ""))
        elif len(tight := [s for s, n in have.items() if n == need]) > long:
            facts[t.task_id].append(f"{rule}で、入れる人がちょうど{need}人しかいない({when(tight)})。その間は休憩を取れない")

    for q in rules.quotas:
        t, who = ctx.tasks[q.task_id], who_text(q.rule.params["who"])
        if q.low and q.rule.hardness == "hard":
            lacking(q.rule, q.slots, q.low, q.who, f"{who}を{q.low}人以上入れる決まり")
            if t.max_staff is not None and q.low > t.max_staff:
                facts[t.task_id].append(f"最大{t.max_staff}名に対し、{who}を{q.low}人以上入れる決まりがある")
    only: dict[str, list[str]] = defaultdict(list)
    rule = {}
    for (tid, sid), bans in rules.closed.items():
        for _, c in bans:
            only[c.constraint_id].append(sid)
            rule[c.constraint_id] = c
    for cid, slots in only.items():
        c, t = rule[cid], ctx.tasks[rule[cid].params["task_id"]]
        who = who_text(c.params["who"])
        if t.min_staff:
            lacking(c, slots, t.min_staff, ctx.people,
                    f"{who}{'だけにする' if c.params['bound'] == 'all' else 'を入れない'}決まりで、最低{t.min_staff}名")
        guests = sum(tid == t.task_id and pid in ctx.people and not belongs(ctx.people[pid].bureau, t.owner_bureau)
                     for tid, pid in rules.exempt - rules.invited)
        if c.params["bound"] == "all" and guests and t.level == 3 and t.owner_bureau and not t.is_cross_bureau:
            facts[t.task_id].append(f"{t.owner_bureau}の人だけの業務だが、{who}の決まりに合うほかの局の人が{guests}人いる。例外として入れる")


def _tight(cap: Capacity) -> list[Finding]:
    out = []
    for group, have in cap.have.items():
        need = cap.need(group)
        flags = [0 < n <= h and n >= TIGHT_RATIO * h for n, h in zip(need, have)]
        for r in ranges(flags):
            if len(r) < TIGHT_SLOTS:
                continue
            spare = min(have[i] - need[i] for i in r)
            out.append(Finding(
                kind="tight", ask=group, title=f"{_span(r)} 休憩に回せる人がほとんどいない",
                facts=[f"{len(r) / 4:g}時間続けて、出勤できる人の9割以上が必要。"
                       f"手が空くのは最少で{spare}名"],
                question="この時間帯に、人数を減らせる業務はありますか？",
                task_ids=[tid for tid, t in cap.tasks.items()
                          if cap.demand(group, t) and cap.active[tid] & set(r)],
                slots=[cap.slots[i] for i in r], size=len(r)))
    return out


def _past_gaps(schema: IntermediateSchema, cap: Capacity) -> list[Finding]:
    """schema.assignments を過去の実績とみなし、最低人数と比べる。"""
    ctx = EvalContext(schema, schema.assignments)
    out = []
    answers = last_answers(schema)
    here = {pid for pid in ctx.people for sid in ctx.slots if (pid, sid) not in ctx.unavailable}
    away = [p.bureau for pid, p in ctx.people.items() if pid not in here]
    for tid, t in cap.tasks.items():
        # 回答をもらった業務は、過去と違っていても聞き直さない
        if not t.min_staff or not cap.active[tid] or tid in answers:
            continue
        actual = [len(ctx.members.get((tid, cap.slots[i]), ())) for i in sorted(cap.active[tid])]
        mid = median(actual)
        # 海外などで1日中来られない人も数えて、人数を決めた業務があった。不足がその人数以内なら、それを疑う
        absent = sum(belongs(b, t.owner_bureau) for b in away)
        counted = any(actual) and absent >= t.min_staff - mid > 0
        if mid > PAST_RATIO * t.min_staff and not counted:
            continue
        facts = (["過去のシフトでは、1日を通して誰も入っていない"] if not any(actual) else
                 [f"最低{t.min_staff}名に対し、過去のシフトの中央値は{mid:g}名"
                  f"(最少{min(actual)}名・最多{max(actual)}名)"])
        if counted:
            facts.append(f"{t.owner_bureau}には、この日ずっと来られない人が{absent}名いる。"
                         "その人も数えて決めた人数かもしれない")
        out.append(Finding(
            kind="past_gap", ask=t.owner_bureau or ALL, title=_label(t), facts=facts,
            question="この業務は今も必要ですか？名簿外の人が担当していますか？" if not any(actual)
            else "実際には何名いれば回りますか？人が足りずに困りましたか？",
            task_ids=[tid], fields=["min_staff"], size=round((t.min_staff - mid) * len(actual))))
    return out


def _habits(schema: IntermediateSchema, pasts: Iterable[IntermediateSchema]) -> list[Finding]:
    """過去のシフトの人選の偏り。決まりとは限らないので、だけ・何人以上・偶然のどれかを聞く。"""
    answers = last_answers(schema)
    ruled = {c.params["task_id"] for c in schema.constraints if c.type == "member"}
    out = []
    for t, found in collect_habits(schema, pasts):
        # 決まりを書いた業務、確認済みの業務、やらない業務は聞かない
        if t.task_id in ruled or answers.get(t.task_id) == {} or t.max_staff == 0:
            continue
        facts = [h.fact() + ("" if who else "。今の名簿に、その部門の人はいない") for who, hs in found for h in hs]
        if t.remark_raw:
            facts.append(f"備考: {t.remark_raw.strip()}")
        if t.detail_raw:
            facts.append(f"タスク内容: {clean(t.detail_raw)[:100]}")
        out.append(Finding(
            kind="habit", ask=t.owner_bureau or ALL, title=_label(t), facts=facts, task_ids=[t.task_id],
            question="これは決まりですか？決まりなら、どんな人を何人(「だけ」「1人以上」など)入れるかを教えてください。"
                     "たまたまなら「今のままでよい」と答えてください。",
            who=found[0][0], fields=["who", "count"], size=len(found[0][1])))
    return out


def diagnose(schema: IntermediateSchema, use_past: bool = False,
             habits: Iterable[IntermediateSchema] = ()) -> list[Finding]:
    """use_past=False なら、schema.assignments(過去のシフト)は見ない。habits は、人選の偏りを調べる過去のシフト。"""
    cap = Capacity.of(schema)
    found = _contradictions(cap) + _missing(schema, cap) + _people(schema) + _tight(cap)
    found += _habits(schema, habits)
    if use_past:
        found += _past_gaps(schema, cap)
    order = list(KINDS)
    return sorted(found, key=lambda f: (order.index(f.kind), -f.size, f.title))


def to_markdown(findings: list[Finding]) -> str:
    """聞く相手ごとにまとめた質問票。"""
    count = {k: sum(f.kind == k for f in findings) for k in KINDS}
    lines = ["# ルールの確認票", "",
             " / ".join(f"{KINDS[k]} {n}件" for k, n in count.items() if n) or "問題は見つからなかった"]
    if not count["contradiction"]:
        lines += ["", "食事の時間と、誰を入れるかの決まりを考えなければ、最低人数は、出勤できる人数の範囲ですべて満たせる。"]
    by_ask = defaultdict(list)
    for f in findings:
        by_ask[f.ask].append(f)
    for ask in sorted(by_ask, key=lambda a: (a != ALL, a)):
        lines += ["", f"## {'全体(執行部)' if ask == ALL else ask}"]
        for f in by_ask[ask]:
            lines += ["", f"### 【{KINDS[f.kind]}】{f.title}", *(f"- {x}" for x in f.facts)]
            if f.options:
                lines += ["- 直し方の候補:", *(f"    - {x}" for x in f.options)]
            lines += ["", f"**質問**: {f.question}"]
    return "\n".join(lines) + "\n"


def main() -> None:
    from .sheet import AnswerError, read_answers, write_sheet  # sheet がこのモジュールを使うため

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="正規化レイヤーが出力した中間スキーマ JSON")
    ap.add_argument("--sheet", help="局ごとの記入欄が付いた質問票(.xlsx)の出力先")
    ap.add_argument("--top", type=int, default=10, metavar="N",
                    help="質問票に載せる、局ごとの質問の数。影響の大きいものから選ぶ。0 なら全部(既定は10)")
    ap.add_argument("--answers", nargs="+", default=[], metavar="XLSX",
                    help="記入済みの質問票。局ごとに別々のファイルで返ってきてもよい")
    ap.add_argument("--fixes", help="委員の回答を反映する修正 JSON")
    ap.add_argument("--past", action="store_true",
                    help="中間スキーマに入っている過去のシフトとも比べる")
    ap.add_argument("--habits", nargs="*", metavar="JSON",
                    help="過去のシフトから、書かれていない人選の決まりの候補を探す。別の年や日の中間スキーマも渡せる")
    ap.add_argument("--out", help="確認票(Markdown)の出力先。省略時は画面に出す")
    ap.add_argument("--save-schema", help="修正を反映した中間スキーマの出力先")
    args = ap.parse_args()

    if args.top < 0:
        ap.error("--top は0以上にする")
    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    if args.fixes:
        schema = apply_fixes(schema, load_fixes(args.fixes))
    if args.sheet and Path(args.sheet).exists():
        ap.error(f"{args.sheet} がすでにある。記入済みかもしれないので上書きしない")
    if args.answers:
        try:
            got = read_answers(args.answers, schema)
        except AnswerError as e:
            sys.exit(f"✗ {e}")
        schema = apply_fixes(schema, got.fixes)
        print(got.summary())
    if args.past and not schema.assignments:
        ap.error("中間スキーマに過去のシフトが入っていないので、--past は使えない")
    pasts = []
    if args.habits is not None:
        pasts = ([schema] if schema.assignments else []) + [
            IntermediateSchema.model_validate_json(Path(p).read_text(encoding="utf-8")) for p in args.habits]
        if not any(p.assignments for p in pasts):
            ap.error("過去のシフトがないので、--habits で調べられない。シフトの入った中間スキーマを渡す")
    findings = diagnose(schema, use_past=args.past, habits=pasts)
    text = to_markdown(findings)
    if args.sheet:
        tabs = write_sheet(args.sheet, schema, findings, args.top or None)
        print(f"✓ wrote {args.sheet}\n  " + "、".join(
            f"{k} {len(t.rows)}問" + (f"(ほか{t.left_out}問)" if t.left_out else "") for k, t in tabs.items()))
        if any(t.left_out for t in tabs.values()) and not args.out:
            print("  省いた質問は、--out を付けると全部見られる")
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"✓ wrote {args.out}\n  {text.splitlines()[2]}")
    elif not args.sheet:
        print(text)
    if args.save_schema:
        Path(args.save_schema).write_text(
            json.dumps(schema.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
        print(f"✓ wrote {args.save_schema}")


if __name__ == "__main__":
    main()
