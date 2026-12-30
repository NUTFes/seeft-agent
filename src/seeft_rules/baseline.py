"""LLM を使わず、語の決まりだけでルールを読む。LLM の結果と比べる相手にする。

    python -m seeft_rules.baseline out/語の決まり.json [--set test]

備考に書かれた、よくある短い書き方だけを読む。1つも当てはまらない文は、委員に聞く。
練習用の例文だけを見て作った決まりを使う(本番用に合わせて直さない)。
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from seeft_normalize.schema import IntermediateSchema
from seeft_normalize.source import clean

from .reading import FLAGS, known_who
from .score import SETS, load_examples, load_world

_BOUNDS = [("min", r"最低|以上|必ず|必要|は入れる"), ("max", r"まで|以内|以下|多くても"), ("opt", r"できれば|ほしい")]
_WORDS = {"rookie": "新入生", "car": "車", "license": "免許", "health_check": "検便", "tent": "テント"}
assert _WORDS.keys() == FLAGS.keys()


def _bound(text: str) -> str:
    return next((b for b, p in _BOUNDS if re.search(p, text)), "stated")


def read(text: str, task_id: str | None, schema: IntermediateSchema) -> dict:
    ask = {"questions": [f"「{text}」はどういう決まりですか？"]}
    s = clean(text)
    task = next((t for t in schema.tasks if t.task_id == task_id), None)
    if not task:
        return ask
    if people := re.findall(r"〔(P\d+)〕", s):
        return {"rules": [{"type": "person", "task_id": task_id, "people": people,
                           "bound": "any" if re.search(r"か〔|少なくとも", s) else "all"}]}
    who = [w for w in sorted(known_who(schema)) if w.split(":")[-1] in s] + [
        k for k, v in _WORDS.items() if v in s]
    number = re.search(r"(\d+)[人名]", s)
    if len(who) == 1:
        rule = {"type": "member", "task_id": task_id, "who": who}
        if re.search(r"のみ|だけ", s):
            return {"rules": [rule | {"bound": "all"}]}
        if number:
            bound = _bound(s)
            return {"rules": [rule | {"bound": "min" if bound == "opt" else bound, "n": int(number[1])}]}
        return {"rules": [rule | {"bound": "min", "n": 1}]} if "必須" in s else ask
    if number and not who:
        return {"rules": [{"type": "staff", "task_id": task_id, "bound": _bound(s), "n": int(number[1])}]}
    return ask


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--set", choices=SETS, default="test", dest="name")
    args = ap.parse_args()
    schema = load_world()
    answers = {e.id: read(e.text, e.task, schema) for e in load_examples(args.name)}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(answers, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ wrote {args.out}({len(answers)}件)")


if __name__ == "__main__":
    main()
