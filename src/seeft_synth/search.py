"""ダミーデータで soft の配点を探索する。

    uv run python -m seeft_synth.search [--real 中間スキーマJSON] [--cache 測定結果JSON]

測定には時間がかかるので、--cache があれば結果を保存し、次回は読み込んで探索だけを行う。
採点式・欠陥・生成のどれかを変えたら、キャッシュを消してから実行する。

目的: 欠陥の種類ごとに「今の配点での減点に対する倍率」を出し、その最小値を最大にする。
つまり、どの欠陥も今より見分けやすくなる配点を探す。
比で見るので「どの欠陥がより悪いか」という価値判断は、今の配点のものを引き継ぐ。

「一番弱い欠陥の減点そのものを最大にする」目的も試したが、採用しなかった。
反応の弱い concentrate に引っ張られ、warp と load_balance が上限に張り付いて、
複合欠陥の優劣の正解率も今の配点より下がったため。
"""

from __future__ import annotations

import argparse
import json
import os
import random
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from seeft_eval.config import load_config
from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.soft_scores import SCORERS, run_soft_scores
from seeft_normalize.schema import Assignment, IntermediateSchema

from .degrade import DEFECTS, LOOPHOLES, degrade
from .generate import generate

TYPES = list(SCORERS)
LEVELS = (0.2, 0.4, 0.6, 0.8, 1.0)
LOWER, UPPER = 4.0, 30.0  # どの項目も残し、1項目に偏らせない
N_PAIRS = 12              # seed ごとの「複合欠陥」の比較の組数


def _satisfaction(schema, assignments) -> list[float]:
    return [i.satisfaction for i in run_soft_scores(schema, assignments).items]


def measure(schema: IntermediateSchema, base: list[Assignment], seed: int) -> dict:
    """1つのシフトについて、欠陥の種類 × 強さごとの充足度を測る。"""
    rng = random.Random(f"pairs:{seed}")
    out = {"base": _satisfaction(schema, base), "ladder": {}, "hard": {}, "pairs": []}
    for name in [*DEFECTS, *LOOPHOLES]:
        shifts = [degrade(schema, {name: lv}, seed, base) for lv in LEVELS]
        out["ladder"][name] = [_satisfaction(schema, a) for a in shifts]
        out["hard"][name] = run_hard_checks(schema, shifts[-1]).total  # 最も強い段階だけ
    for _ in range(N_PAIRS):
        # better はどの欠陥も worse 以下なので、価値判断なしに優劣が決まる
        better = {d: rng.choice((0, 0, 0.2, 0.4)) for d in DEFECTS}
        worse = dict(better)
        for d in rng.sample(list(DEFECTS), 3):
            worse[d] = min(1.0, worse[d] + 0.4)
        out["pairs"].append([_satisfaction(schema, degrade(schema, x, seed, base))
                             for x in (better, worse)])
    return out


def _measure_source(source: int | str) -> dict:
    """source は、ダミーデータの seed か、中間スキーマ JSON のパス。"""
    if isinstance(source, int):
        schema = generate(source)
    else:
        with open(source, encoding="utf-8") as f:
            schema = IntermediateSchema.model_validate(json.load(f))
    return measure(schema, schema.assignments, source if isinstance(source, int) else 0)


def _measure_all(sources: list[int | str], cache: str | None) -> list[dict]:
    if cache and os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            saved = json.load(f)
        if saved["sources"] != sources:
            raise ValueError(f"{cache} は別の条件で測定した結果: {saved['sources']}")
        return saved["results"]
    with ProcessPoolExecutor() as pool:
        results = list(pool.map(_measure_source, sources))
    if cache:
        with open(cache, "w", encoding="utf-8") as f:
            json.dump({"sources": sources, "results": results}, f)
    return results


def drops(results: list[dict], names: list[str]) -> np.ndarray:
    """[欠陥, 項目] 手本からの充足度の低下。seed と level の平均。"""
    return np.array([np.mean([np.array(r["base"]) - np.array(r["ladder"][n])
                              for r in results], axis=(0, 1)) for n in names])


def candidates(n: int, rng: np.random.Generator) -> np.ndarray:
    """下限・上限を満たし、合計100になる配点の候補。"""
    w = LOWER + (100 - LOWER * len(TYPES)) * rng.dirichlet(np.ones(len(TYPES)), size=n)
    return w[(w <= UPPER).all(axis=1)]


def gain(drop: np.ndarray, current: np.ndarray, w: np.ndarray) -> np.ndarray:
    """今の配点に対する減点の倍率の、全欠陥での最小値。"""
    return (w @ (drop / (drop @ current)[:, None]).T).min(axis=-1)


def best(drop: np.ndarray, current: np.ndarray, pool: np.ndarray,
         rng: np.random.Generator) -> np.ndarray:
    """gain が最大になる配点。候補から選び、周辺を細かく探す。"""
    w = pool[gain(drop, current, pool).argmax()]
    for step in (4, 2, 1, 0.5, 0.25):
        for _ in range(40):
            near = np.clip(w + rng.normal(0, step, (1000, len(TYPES))), LOWER, UPPER)
            near *= 100 / near.sum(axis=1, keepdims=True)
            near = np.vstack([w, near[((near >= LOWER) & (near <= UPPER)).all(axis=1)]])
            w = near[gain(drop, current, near).argmax()]
    return w


def report(label: str, w: np.ndarray, results: list[dict]) -> None:
    names = [*DEFECTS, *LOOPHOLES]
    d = drops(results, names) @ w
    pairs = np.array([p for r in results for p in r["pairs"]]) @ w
    ladder = np.array([[[r["base"], *r["ladder"][n]] for n in DEFECTS] for r in results]) @ w
    print(f"[{label}] " + " ".join(f"{t}={x:.0f}" for t, x in zip(TYPES, w)))
    print("  平均の減点: " + " ".join(f"{n}={x:.1f}" for n, x in zip(names, d))
          + f"")
    print(f"  手本の点 {np.mean([np.dot(r['base'], w) for r in results]):.1f}"
          f"(±{np.std([np.dot(r['base'], w) for r in results]):.1f})"
          f"  複合欠陥の優劣の正解率 {(pairs[:, 0] > pairs[:, 1]).mean():.1%}"
          f"  1段階強めて点が下がる率 {(np.diff(ladder, axis=2) < 0).mean():.1%}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--train", type=int, default=14, help="探索に使う seed の数。残りは検証用")
    ap.add_argument("--real", help="実データの中間スキーマ JSON。検証だけに使う")
    ap.add_argument("--cache", help="測定結果の保存先")
    args = ap.parse_args()

    sources = [*range(args.seeds), *([args.real] if args.real else [])]
    results = _measure_all(sources, args.cache)
    train, test, real = (results[:args.train], results[args.train:args.seeds],
                         results[args.seeds:])
    print("手本からの充足度の低下(行=欠陥、列=項目。探索用の平均)")
    print(" " * 14 + "".join(f"{t[:9]:>10}" for t in TYPES) + "   hard増")
    names = [*DEFECTS, *LOOPHOLES]
    for n, row in zip(names, drops(train, names)):
        print(f"{n:14}" + "".join(f"{x:10.3f}" for x in row)
              + f"{np.mean([r['hard'][n] for r in train]):8.0f}")

    rng = np.random.default_rng(0)
    pool_w = candidates(200_000, rng)
    d = drops(train, names)
    current = np.array([load_config().weights[t] for t in TYPES])
    found = best(d, current, pool_w, rng)
    print()
    sets = [("探索用ダミー", train), ("検証用ダミー", test)]
    if real:
        sets.append(("実データ", real))
    for label, data in sets:
        for name, w in (("現在", current), ("探索結果", found)):
            report(f"{label}/{name}", w, data)

    print("\n今の配点に対する減点の倍率(全欠陥での最小値): "
          f"探索用 {gain(d, current, found):.2f}  検証用 {gain(drops(test, names), current, found):.2f}")
    # 最良とほぼ同じ配点がどれだけ広く散らばるか。幅が広い項目は、データからは決まらない
    near = np.clip(found + rng.normal(0, 4, (400_000, len(TYPES))), LOWER, UPPER)
    near *= 100 / near.sum(axis=1, keepdims=True)
    near = near[((near >= LOWER) & (near <= UPPER)).all(axis=1)]
    g = gain(d, current, near)
    ok = near[g >= 1 + 0.8 * (gain(d, current, found) - 1)]
    print(f"改善幅が最良の8割以上になる配点の範囲({len(ok)}通り)")
    for t, c, w, lo, hi in zip(TYPES, current, found, ok.min(axis=0), ok.max(axis=0)):
        print(f"  {t:15} 現在 {c:4.0f} → {w:5.1f}   範囲 {lo:5.1f} – {hi:5.1f}")


if __name__ == "__main__":
    main()
