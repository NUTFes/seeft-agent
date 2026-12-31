"""誰を入れるかの決まり(特定の人、部門・車など)を、ファイルから中間スキーマに入れる。

    # 備考に名前や部門・車などがある業務を抜き出して、下書きを作る(人が確かめて直す)
    uv run python -m seeft_rules.people 中間スキーマJSON --draft 決まり.local.yaml
    # 決まりを中間スキーマに入れる。後のコマンドには、できた JSON を渡す
    uv run python -m seeft_rules.people 中間スキーマJSON 決まり.local.yaml --out 決まり入り.json

ファイルの書き方(実名が入るので、名前を *.local.yaml にするか、docs/ か out/ に置く)

    - 業務: 受付
      入れる: [姓 名, 姓 名]        # 全員を、業務の間ずっと
    - 業務: 本部待機
      だれか入れる: [姓 名, 姓 名]  # どの時間も、少なくとも1人
      開始: "10:00"
      終了: "12:00"
    - 入れない: [姓 名]             # 業務を書かなければ、すべての業務
      開始: "20:00"
    - 業務: 氷購入
      どんな人: 車を出せる人        # [局長, 部門長] のように並べれば、どれかに当てはまる人
      何人: 1人以上                 # だけ / 1人以上 / 2人まで / ちょうど2人 / 入れない

「どんな人」に書けるもの: 〇〇部門、〇〇局、他局、委員長などの役職、B1〜D3、院生、新入生、男性、女性、車を出せる人、
準中型免許のある人、検便を出した人、テントを立てられる人。名簿の欄が空欄の人は、当てはまらないとみなす。

書かなくてよい項目: 開始・終了、離れてよい(分)、できれば(true なら、守れなくても違反にしない)、元の文。
「離れてよい」を書かなければ、連続稼働の上限(4時間)より長い業務では、休憩の分(2時間)だけ離れてよいとみなす。
"""

from __future__ import annotations

import argparse
import difflib
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

import yaml

from seeft_diagnose.fixes import ANSWERED
from seeft_eval.config import load_config
from seeft_eval.context import EvalContext
from seeft_eval.hard_checks import PEOPLE_TYPES
from seeft_eval.member_rules import MemberParams, matches
from seeft_eval.people_rules import PeopleRules, PersonParams
from seeft_normalize.schema import Constraint, IntermediateSchema
from seeft_normalize.source import clean, name_key, pad_time
from seeft_normalize.slots import TIME_TO_INDEX

from .members import HOW, draft_members, members_text, read_count, read_who, vocabulary

BOUNDS = {"入れる": "all", "だれか入れる": "any", "入れない": "none"}
KEYS = {"業務", *BOUNDS, "どんな人", "何人", "開始", "終了", "離れてよい", "できれば", "元の文"}
SLOT_MINUTES = 15


class RuleError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("決まりを読めない:\n" + "\n".join(f"- {e}" for e in errors))


def _near(word: str, known) -> str:
    near = difflib.get_close_matches(word, known, n=2, cutoff=0.6)
    return f"。「{'」「'.join(near)}」のことか" if near else ""


def _time(v) -> str | None:
    # 引用符のない 20:00 を、YAML は60進数の 1200 と読む
    if isinstance(v, int) and not isinstance(v, bool):
        v = f"{v // 60}:{v % 60:02d}"
    t = pad_time(v)
    return t if t in TIME_TO_INDEX or t == "24:00" else None


def read_rules(items, schema: IntermediateSchema) -> list[Constraint]:
    """YAML の中身を CONSTRAINT にする。読めないところは、全部集めてから知らせる。"""
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise RuleError(["「- 業務: 〇〇」の形の一覧で書く"])
    ctx, config = EvalContext(schema, []), load_config()
    people = {name_key(p.name): p.person_id for p in schema.people}
    ids = {p.person_id for p in schema.people}
    tasks = defaultdict(list)
    for t in schema.tasks:
        tasks[clean(t.name)].append(t)
        tasks[t.task_id].append(t)
    words = vocabulary(schema)
    out, errors = [], []
    for i, x in enumerate(items, start=1):
        said = [k for k in BOUNDS if k in x]
        bad = [f"知らない項目「{k}」{_near(str(k), KEYS)}" for k in x if k not in KEYS]
        member = "どんな人" in x or "何人" in x
        if len(said) + member != 1:
            bad.append(f"「{'」「'.join(BOUNDS)}」「どんな人」のどれか1つを書く")
        names = [n for k in said for n in (x[k] if isinstance(x[k], list) else [x[k]])]
        if said and not any(n for n in names):
            bad.append("人の名前がない")
        pids = []
        for n in filter(None, names):
            if pid := str(n) if str(n) in ids else people.get(name_key(str(n))):
                pids.append(pid)
            else:
                bad.append(f"名簿にない名前「{n}」{_near(name_key(str(n)), people)}")
        who, count = [], None
        if member:
            for w in filter(None, x["どんな人"] if isinstance(x.get("どんな人"), list) else [x.get("どんな人")]):
                if found := read_who(w, words):
                    who += found
                else:
                    bad.append(f"「どんな人」に書けない語、または名簿に1人もいない部門「{w}」{_near(name_key(str(w)), words)}")
            if not x.get("どんな人"):
                bad.append("「どんな人」がない")
            if not (count := read_count(x.get("何人") or "")):
                bad.append(f"「何人」は、{HOW}で書く: {x.get('何人') or '空欄'}")
            if "離れてよい" in x:
                bad.append("「離れてよい」を書けるのは「入れる」だけ")
        same = tasks.get(clean(x.get("業務")), []) if x.get("業務") else []
        if x.get("業務") and not same:
            bad.append(f"この日にない業務「{x['業務']}」{_near(clean(x['業務']), tasks)}")
        elif len(same) > 1:
            bad.append(f"「{x['業務']}」が{len(same)}つある。名前の代わりに番号で書く: "
                       + "、".join(f"{t.task_id}({t.start_time}〜{t.end_time})" for t in same))
        elif (said or member) and not same and said != ["入れない"]:
            bad.append("「業務」を書く(省略できるのは「入れない」だけ)")
        elif same and schema.is_meal(same[0]):
            bad.append(f"「{x['業務']}」は食事なので、人を指定できない")
        times = {}
        for k, key in (("開始", "start"), ("終了", "end")):
            if k in x and not (t := _time(x[k])):
                bad.append(f"「{k}」が 6:00〜24:00 の15分刻みの時刻でない: {x[k]}")
            elif k in x:
                times[key] = t
        leave = x.get("離れてよい")
        if leave is not None and (type(leave) is not int or leave < 0 or leave % SLOT_MINUTES):
            bad.append(f"「離れてよい」は15分刻みの分で書く: {leave}")
        if not isinstance(x.get("できれば", False), bool):
            bad.append("「できれば」は true か false で書く")
        if bad:
            errors += [f"{i}件目({x.get('業務') or '業務なし'}): {b}" for b in bad]
            continue
        bound = count[0] if member else BOUNDS[said[0]]
        try:
            params = (MemberParams(task_id=same[0].task_id, who=list(dict.fromkeys(who)), bound=bound, n=count[1], **times)
                      if member else
                      PersonParams(task_id=same[0].task_id if same else None, people=pids, bound=bound,
                                   leave=(leave or 0) // SLOT_MINUTES, **times))
        except ValueError as e:
            errors += [f"{i}件目: {d['msg'].removeprefix('Value error, ')}" for d in e.errors()]
            continue
        slots = [s for s in ctx.active_slots(same[0]) if (params.start or "") <= ctx.slots[s].time
                 < (params.end or "24:00")] if same else [1]
        if not slots:
            errors.append(f"{i}件目({x['業務']}): 業務の時間({same[0].start_time or '空欄'}〜"
                          f"{same[0].end_time or '空欄'})に、当てはまるコマがない")
            continue
        if member and not any(matches(p, who, same[0].owner_bureau) for p in schema.people):
            errors.append(f"{i}件目({x['業務']}): 「{x['どんな人']}」に当てはまる人が、名簿に1人もいない")
            continue
        if not member and bound == "all" and leave is None and len(slots) > config.fatigue.max_consecutive_slots:
            params.leave = config.break_.block_len_slots * config.break_.min_blocks
        out.append(Constraint(constraint_id=f"H{10 if member else 9}:{i}", type="member" if member else "person",
                              hardness="soft" if x.get("できれば") else "hard",
                              raw_text=clean(x.get("元の文")) or None, params=params.model_dump(exclude_none=True)))
    if errors:
        raise RuleError(errors)
    return out


def apply_rules(schema: IntermediateSchema, rules: list[Constraint]) -> IntermediateSchema:
    """前にファイルから入れた決まりは、置き換える。質問票の回答から作ったものは残す。"""
    return schema.model_copy(update={
        "constraints": [c for c in schema.constraints if c.type not in PEOPLE_TYPES or c.constraint_id.startswith(ANSWERED)] + rules})


def draft(schema: IntermediateSchema) -> tuple[list[dict], list[str]]:
    """備考に名簿の名前や、部門・車などがある業務を抜き出す。(決まりの下書き, 人が決めること)

    名前があれば「入れる」、部門などがあれば「1人以上」か「だけ」とみなすだけで、文の意味は読まない。必ず人が確かめる。
    """
    keys: dict[str, set[str]] = defaultdict(set)
    names = {p.person_id: p.name for p in schema.people}
    for p in schema.people:
        parts = clean(p.name).split(" ")
        for k in {name_key(p.name), parts[0], parts[-1]}:
            if len(k) > 1:  # 1文字の姓は、ふつうの語と見分けられない
                keys[k].add(p.person_id)
    items, asks, words = [], [], vocabulary(schema)
    for t in schema.tasks:
        key = t.task_id if sum(x.name == t.name for x in schema.tasks) > 1 else t.name
        rest, found = name_key(t.remark_raw or ""), []
        for k in sorted(keys, key=lambda k: (-len(k), k)):
            if (at := rest.find(k)) >= 0:
                found.append((at, k))
                rest = rest.replace(k, "\0" * len(k))
        sure = [names[next(iter(keys[k]))] for _, k in sorted(found) if len(keys[k]) == 1]
        for _, k in sorted(found):
            if len(keys[k]) > 1:
                who = "、".join(f"{names[p]}" for p in sorted(keys[k]))
                asks.append(f"{t.name}({t.task_id}): 「{k}」は誰か({who})")
        if sure:
            items.append({"業務": key, "入れる": list(dict.fromkeys(sure)),
                          "元の文": clean(t.remark_raw)})
        members, unsure = draft_members(t, schema, words)
        items += [m | {"業務": key, "元の文": clean(t.remark_raw)} for m in members]
        asks += unsure
    return items, asks


def describe_rule(c: Constraint, schema: IntermediateSchema) -> str:
    names = {p.person_id: p.name for p in schema.people}
    task = next((t.name for t in schema.tasks if t.task_id == c.params.get("task_id")), "すべての業務")
    start, end = c.params.get("start"), c.params.get("end")
    when = f" {start or '始め'}〜{end or '終わり'}" if start or end else ""
    if c.type == "member":
        return f"{task}{when}: {members_text(c.params, schema)}" + ("(できれば)" if c.hardness == "soft" else "")
    p = PersonParams.model_validate(c.params)
    what = {"all": "を入れる", "any": "のだれかを入れる", "none": "を入れない"}[p.bound]
    return (f"{task}{when}: {'、'.join(names[x] for x in p.people)}{what}"
            + (f"(計{p.leave * SLOT_MINUTES}分までは離れてよい)" if p.leave else "")
            + ("(できれば)" if c.hardness == "soft" else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("schema", help="正規化レイヤーが出力した中間スキーマ JSON")
    ap.add_argument("rules", nargs="?", help="決まりの YAML")
    ap.add_argument("--draft", metavar="YAML", help="備考から下書きを作る")
    ap.add_argument("--out", metavar="JSON", help="決まりを入れた中間スキーマの出力先")
    args = ap.parse_args()
    if bool(args.draft) == bool(args.rules):
        ap.error("決まりの YAML か --draft の、どちらか1つを指定する")
    schema = IntermediateSchema.model_validate_json(Path(args.schema).read_text(encoding="utf-8"))
    if args.draft:
        if Path(args.draft).exists():
            ap.error(f"{args.draft} がすでにある。直した後かもしれないので上書きしない")
        items, asks = draft(schema)
        head = ["# 備考に名前や部門・車などがある業務の下書き。文の意味は読んでいない。",
                "# 名前があれば「入れる」とした。部門・車などは、「のみ」などがあれば「だけ」、なければ「1人以上」とした。",
                "# 元の文と見比べて直す。いらないものは消す。書き方: python -m seeft_rules.people --help"]
        if asks:
            head += ["#", "# 次のものは決められないので、下書きに入れていない:",
                     *(f"#   {a}" for a in asks)]
        Path(args.draft).write_text("\n".join(head) + "\n\n" + (yaml.safe_dump(
            items, allow_unicode=True, sort_keys=False, width=200) if items else "[]\n"), encoding="utf-8")
        print(f"✓ wrote {args.draft}\n  下書き {len(items)}件、決められないもの {len(asks)}件")
        return
    try:
        text = unicodedata.normalize("NFC", Path(args.rules).read_text(encoding="utf-8"))
        rules = read_rules(yaml.safe_load(text) or [], schema)
    except RuleError as e:
        sys.exit(f"✗ {e}")
    except yaml.YAMLError as e:
        sys.exit(f"✗ {args.rules} を YAML として読めない: {e}")
    schema = apply_rules(schema, rules)
    for c in rules:
        print(f"  {describe_rule(c, schema)}")
    index = PeopleRules.of(EvalContext(schema, []), rules)
    away = [a for a in index.always if not a.slots]
    print(f"✓ {len(rules)}件の決まり" + (f"(うち{len(away)}人は、その時間ずっと不在)" if away else ""))
    if args.out:
        Path(args.out).write_text(schema.model_dump_json(), encoding="utf-8")
        print(f"✓ wrote {args.out}")


if __name__ == "__main__":
    main()
