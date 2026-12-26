"""参照シフトの自己採点(Golden Master)。SCORING.md §7-1。

参照は人手で作った一例なので hard 違反は0にならない。
方式A/B は、この件数を超えるかどうかで比べる。
値が変わったら、制約の定義か正規化が変わっている。意図した変更のときだけ更新する。
"""

from seeft_eval.hard_checks import run_hard_checks


def test_reference_hard_baseline(schema):
    r = run_hard_checks(schema, schema.assignments)
    assert r.counts == {
        "uniqueness": 0, "availability": 102,
        "staff_min": 973, "staff_max": 189, "level_fit": 60}
    assert r.total == 1324
    assert (r.assigned_outside_window, r.assigned_out_of_scope) == (896, 117)


def test_reference_level_breakdown(schema):
    """L3 の44件は、SCORING.md §3.1 で先に数えた値と同じ。"""
    level = {t.task_id: t.level for t in schema.tasks}
    v = [level[x.task_id] for x in run_hard_checks(schema, schema.assignments).violations
         if x.type == "level_fit"]
    assert (v.count(3), v.count(2)) == (44, 16)
