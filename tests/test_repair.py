"""手で直したところを固定した組み直し。名前はすべて架空。"""

import random
from itertools import product

import pytest
from openpyxl import load_workbook

from seeft_eval.context import EvalContext
from seeft_eval.report import load_pins, load_shift, save_shift
from seeft_export.review import changed_cells, find_problems, read_edited, worse_problems
from seeft_export.table import ShiftTable, write_xlsx
from seeft_method_b.run import generate_shift
from seeft_normalize.schema import Assignment
from seeft_repair.run import explain, main, to_text
from seeft_repair.solver import repair
from seeft_synth.generate import generate
from test_diagnose import SLOTS, make_schema
from test_review import key, put


def cell(shift, pid, i):
    return next((a.task_id for a in shift if (a.person_id, a.slot_id) == (pid, SLOTS[i])), None)


def hand(before, *cells):
    """(人, コマの番号, 業務か None) を書き換える。(直した表, 固定するセル) を返す。"""
    now = {(a.person_id, a.slot_id): a for a in before}
    for pid, i, task in cells:
        now[pid, SLOTS[i]] = Assignment(person_id=pid, slot_id=SLOTS[i], task_id=task,
                                        status="assigned" if task else "unassigned")
    return list(now.values()), {(pid, SLOTS[i]) for pid, i, _ in cells}


def hard(schema, shift):
    return {k: p for k, p in find_problems(schema, shift).items() if not p.rest}


def one_slot(*tasks, **kw):
    return make_schema(*(dict(level=1, end_time="06:15") | t for t in tasks), **kw)


def test_free_person_fills_the_gap():
    s = one_slot(dict(task_id="T"))
    before = put("A", "T", 0)
    edited, pins = hand(before, ("A", 0, None))
    r = repair(s, before, edited, pins)
    assert r.proven and not hard(s, r.shift)
    assert cell(r.shift, "A", 0) is None


def test_added_person_is_not_cancelled_by_removing_another():
    """最大人数を超えないかぎり、足した業務の人数は減らさない。"""
    s = one_slot(dict(task_id="T", max_staff=3), dict(task_id="U"), away={("D", 0), ("X", 0)})
    before = put("A", "T", 0) + put("B", "T", 0) + put("C", "U", 0)
    edited, pins = hand(before, ("C", 0, "T"))
    r = repair(s, before, edited, pins)
    assert [cell(r.shift, p, 0) for p in "ABC"] == ["T", "T", "T"]
    assert worse_problems(hard(s, before), hard(s, r.shift)).keys() == {("staff_min", "U", 0)}


def test_person_over_the_maximum_moves_to_the_gap():
    s = one_slot(dict(task_id="T", max_staff=1), dict(task_id="U", max_staff=1))
    before = put("A", "T", 0) + put("B", "U", 0)
    edited, pins = hand(before, ("B", 0, "T"))
    r = repair(s, before, edited, pins)
    assert (cell(r.shift, "B", 0), cell(r.shift, "A", 0)) == ("T", "U")
    assert changed_cells(s, edited, r.shift) == {("A", SLOTS[0])}  # 空いている人を使うより、動く人が少ない


def test_untouched_shortage_is_left_alone():
    s = one_slot(dict(task_id="T"), dict(task_id="U"))
    before = put("A", "T", 0)  # U は直す前から足りない
    edited, pins = hand(before, ("B", 0, "T"), ("A", 0, None))
    r = repair(s, before, edited, pins)
    assert not r.slots and not changed_cells(s, edited, r.shift)


def test_full_task_is_refilled_after_giving_someone_away():
    """最低 = 最大の業務からも、別の人で埋め直せるなら人を出せる(玉突き)。"""
    s = one_slot(dict(task_id="T", level=3), dict(task_id="U", max_staff=1), away={("C", 0)})
    before = put("A", "T", 0) + put("B", "U", 0)
    edited, pins = hand(before, ("A", 0, None))
    r = repair(s, before, edited, pins)  # T に入れるのは B だけ。空いた U には X が入る
    assert not hard(s, r.shift) and (cell(r.shift, "B", 0), cell(r.shift, "X", 0)) == ("T", "U")


@pytest.mark.parametrize("seed", range(90))
def test_nothing_better_exists(seed):
    """1コマ・4人・3業務で、許される置き方を全部試しても、これより違反を減らせない。"""
    rng = random.Random(seed)
    tasks = []
    for t in "TUV":
        low = rng.randint(0, 2)
        tasks.append(dict(task_id=t, level=rng.randint(1, 3), min_staff=low, opt_staff=low,
                          max_staff=low + rng.randint(0, 1), owner_bureau=rng.choice(["総務局", "総務局", "企画局"])))
    s = one_slot(*tasks, away={(rng.choice("ABCX"), 0)} if rng.random() < .3 else ())
    if seed >= 60:  # 兼任の人がいる場合
        for p in s.people[1:3] if seed % 2 else s.people[3:]:
            p.bureau = "企画局, 総務局"
    where = [None, "T", "U", "V"]
    before = [a for p in "ABCX" if (t := rng.choice(where)) for a in put(p, t, 0)]
    edited, pins = hand(before, *((p, 0, rng.choice(where)) for p in rng.sample("ABCX", rng.randint(1, 2))))
    was, mid = hard(s, before), hard(s, edited)
    level = {t.task_id: (t.level, t.owner_bureau) for t in s.tasks}
    bureau = {p.person_id: p.bureau for p in s.people}
    absent = {v.person_id for v in s.availability if not v.available and v.slot_id == SLOTS[0]}
    fits = lambda p, t: t is None or level[t][0] != 3 or level[t][1] in bureau[p].split(", ")
    options = [[now] if (p, SLOTS[0]) in pins or p in absent or not fits(p, now) else [t for t in where if fits(p, t)]
               for p in "ABCX" for now in [cell(edited, p, 0)]]
    pinned_tasks = {cell(edited, p, 0) for p, _ in pins} - {None}

    def score(shift):
        """(新しい違反の数, 足りない人数)。守ることに反する置き方なら None。"""
        now = hard(s, shift)
        size = lambda shift, t: sum(a.task_id == t for a in shift)
        if worse_problems(mid, now) or any(
                size(shift, t) < min(size(edited, t), next(x.max_staff for x in s.tasks if x.task_id == t))
                for t in pinned_tasks):
            return None
        worse = worse_problems(was, now)
        return len(worse), sum(p.size - (was[k].size if k in was else 0)
                               for k, p in worse.items() if k[0] == "staff_min")

    r = repair(s, before, edited, pins)
    found = [score([a for p, t in zip("ABCX", ts) if t for a in put(p, t, 0)]) for ts in product(*options)]
    assert r.proven and score([a for a in r.shift if a.task_id]) == min(x for x in found if x)


def meal_day(**most):
    """T は 11:00–14:00 に1名。昼食は 12:00–13:00 のうち30分。A は 12:00 から、C は 12:30 から食べる。"""
    s = make_schema(dict(task_id="M", name="昼 食事", start_time="12:00", end_time="13:00"),
                    dict(task_id="T", level=1, start_time="11:00", end_time="14:00", opt_staff=1, **most))
    before = put("A", "T", *range(20, 24), *range(26, 32)) + put("A", "M", 24, 25) \
        + put("C", "T", 24, 25) + put("C", "M", 26, 27)
    assert not hard(s, before)
    return s, before


def test_lost_meal_is_put_back_at_another_time():
    s, before = meal_day()
    before += put("B", "T", 22, 23) + put("B", "M", 24, 25)
    edited, pins = hand(before, ("A", 24, "T"), ("A", 25, "T"))
    assert ("meal", "M", "A") in hard(s, edited)
    r = repair(s, before, edited, pins)
    # A の代わりは、もう食べた B。X はその日の仕事がなく、入れると食事が新しく要るようになる
    assert not hard(s, r.shift) and [cell(r.shift, "A", i) for i in range(24, 28)] == ["T", "T", "M", "M"]
    assert [cell(r.shift, "B", i) for i in range(24, 28)] == ["M", "M", "T", "T"]


def test_two_people_swap_their_meals():
    """ほかに代われる人がいなければ、もう1人の食事をずらして入れ替わる。"""
    s, before = meal_day(max_staff=1)
    edited, pins = hand(before, ("A", 24, "T"), ("A", 25, "T"))
    r = repair(s, before, edited, pins)
    assert r.proven and not hard(s, r.shift)
    assert [[cell(r.shift, p, i) for i in range(24, 28)] for p in "AC"] == [["T", "T", "M", "M"], ["M", "M", "T", "T"]]
    sections = dict(explain(s, before, edited, r, pins))
    assert sections["組み直しで食事の時刻が変わった人"] == [
        "A(総務局): 昼 食事 なし → 12:30〜13:00", "C(総務局): 昼 食事 12:30〜13:00 → 12:00〜12:30"]


def test_meal_moves_to_fill_a_gap():
    """食事がなくなった人がいなくても、食事どきの人数不足を埋めるためにずらす。"""
    s, before = meal_day()
    before += put("B", "M", 24, 25) + put("B", "T", 28, 29)
    edited, pins = hand(before, ("C", 24, None), ("C", 25, None))
    r = repair(s, before, edited, pins)
    assert not hard(s, r.shift) and not changed_cells(s, edited, r.shift) & pins
    assert [cell(r.shift, "B", i) for i in range(24, 28)] == ["T", "T", "M", "M"]  # A は 12:30 から仕事がある


def test_pinned_meal_does_not_move():
    s, before = meal_day(max_staff=1)
    edited, pins = hand(before, ("A", 24, "T"), ("A", 25, "T"))
    pins |= {("C", SLOTS[26])}  # 前の回に C の食事を手で決めていた
    r = repair(s, before, edited, pins)
    assert hard(s, r.shift).keys() == {("meal", "M", "A")} and r.proven


@pytest.mark.parametrize("seed", range(30))
def test_nothing_better_exists_with_meals(seed):
    """食事の時間帯2コマ・4人・2業務で、食事の時刻も含めて全部試しても、これより違反を減らせない。"""
    rng = random.Random(seed)
    low = {t: rng.randint(0, 2) for t in "TU"}
    high = {t: n + rng.randint(0, 1) for t, n in low.items()}
    owner = rng.choice([None, "総務局"])  # U は、総務局だけの業務のことがある
    window = dict(start_time="12:00", end_time="12:30")
    s = make_schema(dict(task_id="M", name="昼 食事", meal_slots=1, **window),
                    dict(task_id="W", level=1, start_time="11:45", end_time="12:00"),
                    dict(task_id="Y", level=1, start_time="12:30", end_time="12:45"),
                    *(dict(task_id=t, level=3 if t == "U" and owner else 1, min_staff=low[t], opt_staff=low[t],
                           max_staff=high[t], **window) for t in "TU"))
    fits = {p: [None, "T", *(["U"] if not owner or p != "X" else [])] for p in "ABCX"}
    around = [a for p in "ABCX" for a in put(p, "W", 23) + put(p, "Y", 26)]  # 全員が前後に働くので、食事が要る
    before = list(around)
    for p in "ABCX":
        row = [rng.choice(fits[p]), "M"] if rng.random() < .5 else ["M", rng.choice(fits[p])]
        before += [a for i, t in enumerate(row, 24) if t for a in put(p, t, i)]
    edited, pins = hand(before, *((p, rng.choice([24, 25]), rng.choice(fits[p]))
                                  for p in rng.sample("ABCX", rng.randint(1, 2))))
    row = lambda shift, p: tuple(cell(shift, p, i) for i in (24, 25))
    was, mid = ([row(x, p) for p in "ABCX"] for x in (before, edited))
    count = lambda rows, t, i: sum(r[i] == t for r in rows)
    lack = lambda rows, t, i: max(0, low[t] - count(rows, t, i))
    over = lambda rows, t, i: max(0, count(rows, t, i) - high[t])
    pinned = {(t, i) for p, sid in pins for i in [SLOTS.index(sid) - 24] if (t := mid["ABCX".index(p)][i]) in ("T", "U")}
    cells = list(product("TU", (0, 1)))

    def score(rows):
        """(食事のない人, 新しい違反, 足りない人数)。守ることに反する置き方なら None。"""
        if any(lack(rows, *c) > lack(mid, *c) or over(rows, *c) > over(mid, *c) for c in cells) or any(
                count(rows, t, i) < min(count(mid, t, i), high[t]) for t, i in pinned):
            return None
        short = [lack(rows, *c) - lack(was, *c) for c in cells]
        return (sum("M" not in r for r in rows), sum(n > 0 for n in short)
                + sum(over(rows, *c) > over(was, *c) for c in cells), sum(n for n in short if n > 0))

    options = [[r for r in product([*fits[p], "M"], repeat=2) if r != ("M", "M")
                and all((p, SLOTS[24 + i]) not in pins or r[i] == now[i] for i in (0, 1))
                and ("M" in r or "M" not in now)] for p, now in zip("ABCX", mid)]
    r = repair(s, before, edited, pins)
    assert r.proven
    assert score([row(r.shift, p) for p in "ABCX"]) == min(x for rows in product(*options) if (x := score(rows)))


@pytest.mark.parametrize("free", [range(20, 24), range(28, 32), range(20, 32)])
def test_nobody_is_made_to_need_a_meal(free):
    """空いている人に仕事を足した結果、その人の食事がなくなることはない。"""
    s, before = meal_day()
    edited, pins = hand(before, *(("A", i, None) for i in free if i not in (24, 25)))
    r = repair(s, before, edited, pins)
    assert not any(k[0] == "meal" for k in hard(s, r.shift))
    left = {k[2] for k in hard(s, r.shift)}
    assert not left & {*range(20, 24)}  # 食事の前だけなら、B か X を使える


def test_meal_is_not_put_on_pinned_cells():
    s, before = meal_day()
    edited, pins = hand(before, *(("A", i, "T") for i in range(24, 28)))
    r = repair(s, before, edited, pins)
    assert hard(s, r.shift).keys() == {("meal", "M", "A")} and not changed_cells(s, edited, r.shift) & pins
    text = to_text(explain(s, before, edited, r, pins))
    assert "固定したので動かしていない)\n  A(総務局): 昼 食事の時間がない" in text


@pytest.mark.parametrize("seed", range(3))
def test_random_edits_on_a_full_day(seed):
    """300人の1日を無作為に直す。固定は動かず、どの業務も直した表より悪くならない。"""
    rng = random.Random(seed)
    s = generate(seed)
    before, _ = generate_shift(s, steps=0)
    ctx, order = EvalContext(s, before), [x.slot_id for x in s.slots]
    now = {(a.person_id, a.slot_id): a for a in before}
    pins = set()
    for i in rng.sample(range(12, 60), 12):
        p = rng.choice([p for p in s.people if (t := now.get((p.person_id, order[i]))) and t.task_id])
        t = rng.choice([None, *(t for t in s.tasks if set(order[i:i + 2]) <= set(ctx.active_slots(t))
                              and (t.level != 3 or t.owner_bureau == p.bureau))])
        for sid in order[i:i + 2]:
            if (p.person_id, sid) in ctx.unavailable:
                continue
            pins.add((p.person_id, sid))
            now[p.person_id, sid] = Assignment(person_id=p.person_id, slot_id=sid, task_id=t and t.task_id,
                                               status="assigned" if t else "unassigned")
    edited = list(now.values())
    r = repair(s, before, edited, pins, time_limit=1)
    was, mid, after = (hard(s, x) for x in (before, edited, r.shift))
    assert not worse_problems(mid, after)
    broke, left = worse_problems(was, mid), worse_problems(was, after)
    assert len(left) < len(broke) or not broke
    moved = changed_cells(s, edited, r.shift)
    assert bool(moved) == bool(broke) and not moved & pins and len({p for p, _ in moved}) < 40
    if seed == 0:
        assert repair(s, before, edited, pins, time_limit=1).shift == r.shift  # 何度やっても同じ


@pytest.fixture
def files(tmp_path, monkeypatch, capsys):
    """run(直す前のシフト, 直した表, 接尾辞) でコマンドを動かし、画面の文を返す。"""
    s = one_slot(dict(task_id="T"), dict(task_id="U"), away={("X", 0)})
    (tmp_path / "schema.json").write_text(s.model_dump_json(), encoding="utf-8")
    save_shift(tmp_path / "0.json", put("A", "T", 0) + put("B", "U", 0), [])

    def run(shift, edited, n):
        monkeypatch.setattr("sys.argv", ["run", *(str(tmp_path / x) for x in ("schema.json", shift, edited)),
                                         "--out", str(tmp_path / f"{n}.xlsx"), str(tmp_path / f"{n}.csv"),
                                         "--save-shift", str(tmp_path / f"{n}.json"),
                                         "--report", str(tmp_path / f"{n}.txt")])
        main()
        return capsys.readouterr().out

    def edit(shift, name, *cells):
        before = load_shift(tmp_path / shift)
        write_xlsx(tmp_path / name, ShiftTable(s, hand(before, *cells)[0]))

    return s, tmp_path, run, edit


def test_command_line_keeps_pins_for_the_next_round(files):
    s, path, run, edit = files
    edit("0.json", "e1.xlsx", ("A", 0, None))
    out = run("0.json", "e1.xlsx", 1)
    assert "手で直したところ: 1人・1コマ\n  A(総務局) 6:00〜6:15: 業務T → 空き" in out
    assert "最低人数の不足: 0 → 1 → 0か所" in out
    first = load_shift(path / "1.json")
    assert load_pins(path / "1.json") == {("A", SLOTS[0])}
    assert key(read_edited(path / "1.xlsx", s, first)) == key(first) == key(read_edited(path / "1.csv", s, first))
    notes = [r[0].value for r in load_workbook(path / "1.xlsx")["変更点"].iter_rows()]
    assert notes == [x or None for x in (path / "1.txt").read_text(encoding="utf-8").splitlines()]

    # 2回目。代わりに入った C も外す。空いているのは A だけだが、1回目に空けたので使わない
    assert cell(first, "C", 0) == "T"
    edit("1.json", "e2.xlsx", ("C", 0, None))
    out = run("1.json", "e2.xlsx", 2)
    assert cell(load_shift(path / "2.json"), "A", 0) is None
    assert "残った問題(ほかの業務や食事を今より悪くせずに直す方法がない)\n  業務T 6:00〜6:15: 最低1名に対して0名" in out
    assert "前の回までに直した1コマも固定した" in out


def test_command_line_without_work_to_do(files):
    s, path, run, edit = files
    edit("0.json", "same.xlsx")
    with pytest.raises(SystemExit, match="直したところがない"):
        run("0.json", "same.xlsx", 1)
    edit("0.json", "more.xlsx", ("C", 0, "T"))
    assert "組み直しは不要" in run("0.json", "more.xlsx", 2)
    with pytest.raises(SystemExit):  # 書き出し先がすでにある
        run("0.json", "more.xlsx", 2)
