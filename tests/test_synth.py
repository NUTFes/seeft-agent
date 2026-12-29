"""ダミーデータの生成と、欠陥の入れ方のテスト。"""

import numpy as np
import pytest

from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.soft_scores import run_soft_scores
from seeft_synth.degrade import DEFECTS, Board, degrade
from seeft_synth.generate import generate
from seeft_synth.search import LOWER, TYPES, UPPER, best, candidates, gain


@pytest.fixture(scope="module")
def synth():
    return generate(0)


def satisfaction(schema, assignments):
    return {i.type: i.satisfaction for i in run_soft_scores(schema, assignments).items}


@pytest.mark.parametrize("seed", range(5))
def test_generated_shift_has_no_hard_violation(seed):
    s = generate(seed)
    assert len(s.people) == 300 and len(s.assignments) == 300 * 72
    assert run_hard_checks(s, s.assignments).total == 0
    assert run_soft_scores(s, s.assignments).score > 85


def test_generation_is_reproducible(synth):
    assert generate(0) == synth
    assert generate(1) != synth


def test_names_are_fictional(synth):
    assert all(p.name == f"架空 {i:03d}" for i, p in enumerate(synth.people, start=1))


@pytest.mark.parametrize("name", DEFECTS)
def test_defect_lowers_its_target_item(synth, name):
    target, _ = DEFECTS[name]
    base = satisfaction(synth, synth.assignments)[target]
    shift = degrade(synth, {name: 1.0}, 0)
    assert satisfaction(synth, shift)[target] < base
    assert run_hard_checks(synth, shift).total == 0


@pytest.mark.parametrize("name", [
    "overbind", "lose_breaks", "no_travel", "no_overlap", "concentrate", "long_runs", "chop"])
def test_moving_work_keeps_headcount(synth, name):
    def headcount(assignments):
        return sorted((a.slot_id, a.task_id) for a in assignments if a.status == "assigned")
    assert headcount(degrade(synth, {name: 1.0}, 0)) == headcount(synth.assignments)


def test_degrade_does_not_change_the_original(synth):
    before = [a.model_copy() for a in synth.assignments]
    degrade(synth, {n: 1.0 for n in DEFECTS}, 0)
    assert synth.assignments == before


def test_board_round_trip(synth):
    assert Board(synth).assignments() == synth.assignments


def test_search_improves_every_defect():
    """項目1だけ反応が弱い例。配点を反応の強い項目へ移すのが正しい。"""
    rng = np.random.default_rng(0)
    drop = np.array([[0.1 if i == j == 0 else 0.5 if i == j else 0.1
                      for j in range(len(TYPES))] for i in range(1, len(TYPES))])
    current = np.array([28.0] + [72 / 8] * 8)
    w = best(drop, current, candidates(2000, rng), rng)
    assert w.sum() == pytest.approx(100) and (w >= LOWER).all() and (w <= UPPER).all()
    # 理論上の最良は、項目1を下限の4にして、残り96を8項目に等分したとき
    ideal = (10 + 0.4 * 96 / 8) / (10 + 0.4 * 72 / 8)
    assert gain(drop, current, w) == pytest.approx(ideal, rel=0.005)
    assert w[0] < 6
