"""部門・役職・車などの決まりの、日本語での書き方と、備考からの下書き。

「どんな人」に書く語を who に、「何人」に書く語を bound と n にする。
"""

from __future__ import annotations

import re
from collections import defaultdict

from seeft_eval.member_rules import (
    FLAGS, GRADES, OTHER, ROLES, departments, dept_key, matches, who_text)
from seeft_normalize.schema import IntermediateSchema, Task, belongs
from seeft_normalize.source import clean, name_key

COUNTS = {"以上": "min", "まで": "max", "ちょうど": "exact"}
HOW = "「だけ」「1人以上」「2人まで」「ちょうど2人」「入れない」のどれか"


def vocabulary(schema: IntermediateSchema) -> dict[str, list[str]]:
    """「どんな人」に書ける語(照合用に縮めたもの) → who。"""
    out = {name_key(label): [w] for w, label in FLAGS.items()}
    out |= {name_key(w.split(":")[1]): [w] for w in {*GRADES, *ROLES, "gender:男性", "gender:女性", OTHER}}
    out |= {name_key("院生"): sorted(w for w in GRADES if w[6] in "MD")}
    out |= {name_key(b): [f"bureau:{b}"] for b in schema.bureaus}
    depts = defaultdict(set)
    for p in schema.people:
        for d in departments(p):
            depts[dept_key(d)].add(d)
    for key, names in depts.items():
        who = [f"dept:{min(names)}"]
        out |= {key + "部門": who} | ({} if key in out else {key: who})
    return out


def read_who(word, words: dict[str, list[str]]) -> list[str] | None:
    key = name_key(str(word)).casefold()
    known = {k.casefold(): v for k, v in words.items()}
    return known.get(key) or known.get(re.sub(r"(の人|の方|員)$", "", key))


def read_count(text) -> tuple[str, int | None] | None:
    """「1人以上」→ (min, 1)。「2人」だけなら、上限か下限か分からないので読まない。"""
    s = name_key(str(text))
    if s in ("だけ", "のみ"):
        return "all", None
    if s == "入れない":
        return "none", None
    if m := re.fullmatch(r"(ちょうど)?([1-9]\d*)[人名](以上|まで)?", s):
        if bool(m[1]) != bool(m[3]):
            return COUNTS[m[1] or m[3]], int(m[2])
    return None


def count_text(bound: str, n: int | None) -> str:
    return {"all": "だけ", "none": "入れない", "min": f"{n}人以上", "max": f"{n}人まで", "exact": f"ちょうど{n}人"}[bound]


# ---- 下書き ---------------------------------------------------------------------

_SOFT = re.compile(r"優先|できれば|なるべく|可能なら|ほしい|欲しい|任せたい|望ましい")
_NUMBER = r"\D{0,3}?(?P<n>\d+)?"
_FLAG_WORDS = [("車を出せる人", r"車(?:持ち)?必須"), ("検便を出した人", r"検便"), ("テントを立てられる人", r"テント立て"),
               ("新入生", r"新入生"), ("院生", r"M1・?M2")]
_DEPT = re.compile(r"(?P<name>[^\s、,，+＋/()()。::0-9]*?)部門(?:員|担当|(?=で構成|のみ|だけ|を優先))")
_BUREAU = re.compile(r"(?P<name>[^\s、,，+＋/()()。::0-9]*?局)員?\s*[::]?\s*(?P<n>[1-9]\d*)\s*[人名](?P<bound>以上|まで)?")
_ASK = re.compile(r"部門|委員長|局長|音響|局員|他局|学年|女性|男性")


def _abbreviated(name: str, owner: str | None, schema: IntermediateSchema) -> str | None:
    """「国団」→ 国際団体。担当局の部門のうち、その字を順に含むものが1つだけなら、その略とみなす。"""
    pattern = re.compile(".*".join(map(re.escape, dept_key(name))))
    found = {dept_key(d) for p in schema.people if belongs(p.bureau, owner) for d in departments(p)
             if pattern.match(dept_key(d))}
    return found.pop() if len(dept_key(name)) > 1 and len(found) == 1 else None


def draft_members(task: Task, schema: IntermediateSchema, words: dict[str, list[str]]) -> tuple[list[dict], list[str]]:
    """備考から、部門・車などの決まりを抜き出す。(下書き, 人が決めること)

    「のみ」「だけ」「全員」が続けば「だけ」、そうでなければ「1人以上」(人数があれば、その人数以上)とする。
    「他局員：4人」は、借りてよい人数とみて「4人まで」とする。「情報局員2人」は来てほしい人数とみて「2人以上」とし、
    担当局だけの業務なら「ちょうど2人」とする。
    """
    text = clean(task.notes)
    items, asks, used = [], [], []

    def add(word: str, start: int, end: int, only: bool = False) -> None:
        used.append((start, end))
        after = text[end:end + 8]
        only = only or bool(re.match(r"\s*(者|の人|は|に)*(のみ|だけ|で構成|任せ)", after))
        number = re.match(r"\s*[::]?\s*(\d+)", after) or re.match(r"\s*(\d+)[人名]", after)
        before = re.search(r"(\d+)[人名]は?$", text[:start].rstrip())
        n = int((number or before)[1]) if number or before else 1
        # 言い回しは、その語のある区切りの中だけを見る
        clause = re.split(r"[、,。+/()()]", text[start:])[0]
        item = {"業務": task.name, "どんな人": word, "何人": "だけ" if only else f"{n}人以上"}
        if _SOFT.search(clause):
            item["できれば"] = True
        items.append(item)

    for word, pattern in _FLAG_WORDS:
        if m := re.search(pattern, text):
            add(word, m.start(), m.end())
    for m in _DEPT.finditer(text):
        name = re.sub(r"^.*(全員|できれば|他は|ほかは)", "", m["name"])
        if not name:  # 「部門員のみ」。業務名に部門の名前が入っていれば、その部門とみなす
            inside = {k for k in {dept_key(d) for p in schema.people for d in departments(p)}
                      if len(k) > 2 and k in name_key(task.name).casefold()}
            name = inside.pop() if len(inside) == 1 else ""
        who = words.get(dept_key(name) + "部門") if name else None
        if name and not who and (full := _abbreviated(name, task.owner_bureau, schema)):
            who = words[full + "部門"]
        if who:
            add(who[0].removeprefix("dept:").removesuffix("部門") + "部門", m.start(), m.end(), "全員" in m["name"])
    for m in _BUREAU.finditer(text):
        who = words.get(name_key(m["name"]))
        if not who or not who[0].startswith("bureau:"):
            continue
        guest = task.level == 3 and not belongs(task.owner_bureau or "", m["name"])
        count = m["n"] + "人" + (m["bound"] or ("まで" if who == [OTHER] else "" if guest else "以上"))
        used.append(m.span())
        items.append({"業務": task.name, "どんな人": m["name"], "何人": count if count[-1] != "人" else "ちょうど" + count})
    left = "".join(" " if any(a <= i < b for a, b in used) else ch for i, ch in enumerate(text))
    if m := _ASK.search(left):
        near = ""
        if d := _DEPT.search(left):
            like = [who_text(v) for k, v in words.items() if d["name"] and k.endswith("部門") and dept_key(d["name"]) in k]
            known = d["name"] and not re.search(r"全員|できれば|他は|ほかは", d["name"])
            near = f"。{'か'.join(like)}のことか" if like else "。その部門の人は名簿にいない" if known else "。どの部門か分からない"
        asks.append(f"{task.name}({task.task_id}): 「{text[:60]}」{near}")
    return items, asks


def members_text(params: dict, schema: IntermediateSchema) -> str:
    """「車を出せる人: 1人以上(名簿に131人)」"""
    owner = next(t.owner_bureau for t in schema.tasks if t.task_id == params["task_id"])
    n = sum(matches(p, params["who"], owner) for p in schema.people)
    return f"{who_text(params['who'])}: {count_text(params['bound'], params.get('n'))}(名簿に{n}人)"
