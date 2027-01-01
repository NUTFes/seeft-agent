"""参照シフトの自己採点(Golden Master)。SCORING.md §7-1。

参照は人手で作った一例なので hard 違反は0にならない。
方式A/B は、この件数を超えるかどうかで比べる。
値が変わったら、制約の定義か正規化が変わっている。意図した変更のときだけ更新する。
"""

import pytest

from seeft_eval.hard_checks import run_hard_checks
from seeft_eval.report import evaluate
from seeft_eval.soft_scores import run_soft_scores


def test_reference_hard_baseline(schema):
    r = run_hard_checks(schema, schema.assignments)
    assert r.counts == {
        "uniqueness": 0, "availability": 102,
        "staff_min": 954, "staff_max": 185, "level_fit": 60, "meal": 81, "person": 0, "member": 0}
    assert r.total == 1382
    assert (r.assigned_outside_window, r.assigned_out_of_scope) == (896, 117)


def test_reference_level_breakdown(schema):
    """L3 の44件は、SCORING.md §3.1 で先に数えた値と同じ。"""
    level = {t.task_id: t.level for t in schema.tasks}
    v = [level[x.task_id] for x in run_hard_checks(schema, schema.assignments).violations
         if x.type == "level_fit"]
    assert (v.count(3), v.count(2)) == (44, 16)


def test_reference_soft_baseline(schema):
    """設定を変えると値も変わる。config_hash で、どの設定の値かを示す。"""
    r = run_soft_scores(schema, schema.assignments)
    assert r.config_hash == "c89d1eeb8426"
    assert r.score == pytest.approx(59.7, abs=0.05)
    assert {i.type: (round(i.satisfaction, 3), i.n) for i in r.items} == {
        "wish": (0.9, 226),
        "staff_opt": (0.523, 1958),
        "break": (0.414, 210),
        "warp": (0.493, 572),
        "handover": (0.693, 241),
        "load_balance": (0.792, 226),
        "fatigue": (0.595, 226),
        "break_fairness": (0.324, 210),
        "stint": (0.919, 1513)}


def test_reference_matches_itself(schema):
    r = evaluate(schema, schema.assignments)
    assert r.fidelity.cell_match == r.fidelity.coverage == 1
    assert r.fidelity.compared == 8016 - 117 - 437 - 126  # 対象外のタスクと、人数が未定の「開会式参加」「総務指揮」を除く
    assert r.hard.counts == r.reference_hard_counts
