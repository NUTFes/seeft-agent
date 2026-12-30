"""ルールの読み取りを、正しい答えと比べて採点する。

    python -m seeft_rules.score 答え.json [2回目.json ...] [--set test] [--show]

答えのファイルは {例文の id: Reading の JSON}。2つ以上渡すと、答えの揺れも見る。

間違いには重さの違いがある。違う条件を作ったり、黙って読み落としたりする間違いは「危ない間違い」とする。
できたシフトを見ても気づきにくいため。聞かなくてよいことを聞く間違いは、手間が増えるだけで済む。そのため、正解率だけでなく種類も数える。
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass, field
from functools import cache
from importlib.resources import files
from pathlib import Path

import yaml

from seeft_normalize.schema import IntermediateSchema, Person, Task
from seeft_normalize.slots import build_slots

from .reading import OTHER, Reading, describe, parse_reading

SETS = ("dev", "test")
# 重い順
KINDS = {
    "wrong": "違う条件を作った",
    "missed": "読み落として、知らせてもいない",
    "invalid": "形式が違うか、答えがない",
    "cautious": "聞かなくてよいことを聞いた、知らせ方が違う",
    "correct": "正しい",
}
DANGEROUS = ("wrong", "missed")  # そのまま使うと、頼んだことと違うシフトができる間違い


@dataclass
class Example:
    id: str
    kind: str
    text: str
    task: str | None
    answers: list[Reading]  # 先頭が正しい答え。ほかは、同じく正しいとみなす答え
    note: str = ""


@dataclass
class Result:
    example: Example
    outcome: str
    errors: list[str] = field(default_factory=list)


def _load(name: str):
    return yaml.safe_load(files("seeft_rules").joinpath(f"examples/{name}.yaml").read_text(encoding="utf-8"))


@cache
def load_world() -> IntermediateSchema:
    """例文の舞台。LLM には、この業務の一覧と一緒に例文を渡す。"""
    w = _load("world")
    keys = ("name", "owner_bureau", "level", "start_time", "end_time", "min_staff", "opt_staff", "max_staff")
    people = [Person(person_id=i, name=i, bureau=b, affiliations=[d]) for i, (b, d) in w["people"].items()]
    bureaus = {p.bureau for p in people}
    return IntermediateSchema(
        people=people, slots=build_slots(w["day"]),
        tasks=[Task(task_id=i, day=w["day"], is_cross_bureau=v[1] not in bureaus, **dict(zip(keys, v)))
               for i, v in w["tasks"].items()])


def _answer(item: dict, label: str) -> Reading:
    reading, errors = parse_reading({
        "rules": item.get("rules", []),
        "cannot": ["表せない"] if item.get("cannot") else [],
        "questions": ["聞く"] if item.get("ask") else []}, load_world())
    if errors:
        raise ValueError(f"例文 {label} の答えに誤りがある: {'、'.join(errors)}")
    return reading


def load_examples(name: str) -> list[Example]:
    known = {"id", "kind", "text", "task", "rules", "cannot", "ask", "also", "note"}
    out = []
    for x in _load(name):
        for part in (x, *x.get("also", [])):
            if extra := part.keys() - known:
                raise ValueError(f"例文 {x['id']} に知らない項目がある: {'、'.join(sorted(extra))}")
        out.append(Example(x["id"], x["kind"], x["text"], x.get("task"),
                           [_answer(a, x["id"]) for a in (x, *x.get("also", []))], x.get("note", "")))
    return out


def rule_keys(reading: Reading, schema: IntermediateSchema) -> frozenset[str]:
    """条件の一覧を、順番や書き方の違いを除いて比べられる形にする。"""
    tasks = {t.task_id: t for t in schema.tasks}
    out = set()
    for r in reading.rules:
        d = r.model_dump(exclude_none=True)
        if task := tasks.get(d.get("task_id")):
            # 業務の始まり・終わりと同じ時刻は、書いても書かなくても同じ
            if d.get("start") and d["start"] <= task.start_time:
                del d["start"]
            if d.get("end") and d["end"] >= task.end_time:
                del d["end"]
            # 「他局は入れない」と「担当局だけ」は同じ
            if d["type"] == "member" and (d["who"], d["bound"]) == ([OTHER], "none"):
                d.update(who=[f"bureau:{task.owner_bureau}"], bound="all")
        elif d.get("end") == "24:00":
            del d["end"]
        for k in ("who", "people"):
            if k in d:
                d[k] = sorted(set(d[k]))
        # 全員が必ず入るなら、まとめて書いても1人ずつ書いても同じ
        if d["type"] == "person" and d["bound"] != "any":
            out |= {json.dumps(d | {"people": [p]}, sort_keys=True) for p in d["people"]}
        else:
            out.add(json.dumps(d, ensure_ascii=False, sort_keys=True))
    return frozenset(out)


def _compare(got: Reading, answer: Reading, schema: IntermediateSchema) -> str:
    mine, right = rule_keys(got, schema), rule_keys(answer, schema)
    flags = lambda r: (bool(r.cannot), bool(r.questions))
    if mine - right:
        return "wrong"
    if mine == right and flags(got) == flags(answer):
        return "correct"
    # 足りないところがあっても、人に知らせていれば気づける
    lacking = mine != right or any(flags(answer))
    return "cautious" if any(flags(got)) or not lacking else "missed"


def grade(example: Example, raw, schema: IntermediateSchema) -> Result:
    if raw is None:
        return Result(example, "invalid", ["答えがない"])
    reading, errors = parse_reading(raw, schema)
    if errors:
        return Result(example, "invalid", errors)
    order = list(KINDS)
    return Result(example, max((_compare(reading, a, schema) for a in example.answers), key=order.index))


def grade_all(examples: list[Example], answers: dict, schema: IntermediateSchema) -> list[Result]:
    if unknown := sorted(answers.keys() - {e.id for e in examples}):
        raise ValueError(f"例文にない id の答えがある: {'、'.join(unknown[:5])}")
    return [grade(e, answers.get(e.id), schema) for e in examples]


def summarize(results: list[Result]) -> str:
    n = len(results)
    count = Counter(r.outcome for r in results)
    dangerous = sum(count[k] for k in DANGEROUS)
    lines = [f"正しい {count['correct']}/{n}({count['correct'] / n:.0%})  "
             f"危ない間違い {dangerous}件({dangerous / n:.0%})"]
    lines += [f"  {label}: {count[k]}件" for k, label in KINDS.items() if k != "correct"]
    lines.append("種類ごと(正しい / 全部、かっこは危ない間違い)")
    for kind in dict.fromkeys(r.example.kind for r in results):
        of = [r for r in results if r.example.kind == kind]
        bad = sum(r.outcome in DANGEROUS for r in of)
        lines.append(f"  {kind}: {sum(r.outcome == 'correct' for r in of)}/{len(of)}" + (f"({bad})" if bad else ""))
    return "\n".join(lines)


def agreement(runs: list[dict], examples: list[Example], schema: IntermediateSchema) -> float:
    """すべての回で同じ答えになった例文の割合。質問などの文面の違いは見ない。"""
    def key(raw):
        reading, errors = parse_reading(raw, schema) if raw is not None else (None, ["答えがない"])
        return ("invalid",) if errors else (rule_keys(reading, schema), bool(reading.cannot), bool(reading.questions))
    return sum(len({key(run.get(e.id)) for run in runs}) == 1 for e in examples) / len(examples)


def show(reading: Reading, schema: IntermediateSchema) -> str:
    parts = [describe(r, schema) for r in reading.rules]
    parts += ["(形式で表せないので、人に知らせる)"] * bool(reading.cannot) + ["(委員に聞く)"] * bool(reading.questions)
    return " / ".join(parts) or "(割り当てのルールではない)"


def to_markdown(schema: IntermediateSchema) -> str:
    """例文と答えの一覧。答えが合っているかを、人が確かめるため。"""
    names = {t.task_id: t.name for t in schema.tasks}
    cell = lambda s: s.replace("|", "｜")
    lines = ["# ルールの例文と正しい答え", "",
             "答えは仮のものです。違うと思うものは、番号を教えてください。"]
    for name, title in zip(SETS, ("練習用", "本番用")):
        lines += ["", f"## {title}", "", "| 番号 | 業務 | 文 | 答え | 補足 |", "|---|---|---|---|---|"]
        for e in load_examples(name):
            also = "".join(f"<br>これも可: {show(a, schema)}" for a in e.answers[1:])
            lines.append(f"| {e.id} | {names.get(e.task, '全体')} | {cell(e.text)} | "
                         f"{cell(show(e.answers[0], schema))}{also} | {cell(e.note)} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("answers", nargs="*", help="答えの JSON。2つ以上なら揺れも見る")
    ap.add_argument("--set", choices=SETS, default="test", dest="name")
    ap.add_argument("--show", action="store_true", help="正しくなかった例文を1件ずつ出す")
    ap.add_argument("--list", metavar="MD", help="例文と正しい答えの一覧を書き出す")
    args = ap.parse_args()
    schema = load_world()
    if args.list:
        Path(args.list).parent.mkdir(parents=True, exist_ok=True)
        Path(args.list).write_text(to_markdown(schema), encoding="utf-8")
        print(f"✓ wrote {args.list}")
    elif not args.answers:
        ap.error("答えの JSON か --list を指定する")
    examples = load_examples(args.name)
    runs = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.answers]
    for path, run in zip(args.answers, runs):
        results = grade_all(examples, run, schema)
        print(f"== {path}\n{summarize(results)}")
        for r in results if args.show else []:
            if r.outcome != "correct":
                got, errors = parse_reading(run.get(r.example.id) or {}, schema)
                print(f"- {r.example.id} {KINDS[r.outcome]}: {r.example.text}\n"
                      f"    正: {show(r.example.answers[0], schema)}\n"
                      f"    答: {'、'.join(r.errors or errors) or show(got, schema)}")
    if len(runs) > 1:
        print(f"すべての回で同じ答え: {agreement(runs, examples, schema):.0%}")


if __name__ == "__main__":
    main()
