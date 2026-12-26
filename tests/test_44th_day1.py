"""44th 1日目晴れの実データに対する回帰テスト。

実データは実名を含み git 管理外なので、docs/ にない環境では skip する。
このファイルには集計値だけを書き、実名の期待値は docs/expected_roles.local.json に置く。
"""

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from seeft_normalize.pipeline import LOCAL_CONFIG, build_schema

DATA = Path(__file__).resolve().parents[1] / "docs"
EXPECTED_ROLES = DATA / "expected_roles.local.json"

pytestmark = pytest.mark.skipif(
    not (DATA / LOCAL_CONFIG).exists(), reason="44th の実データがない")


@pytest.fixture(scope="module")
def schema():
    return build_schema(str(DATA), "1日目", "晴れ")


def test_counts(schema):
    c = schema.meta["counts"]
    assert (c["people"], c["tasks_in_scope"], c["slots"], c["availability"], c["assignments"]) \
        == (249, 130, 72, 17928, 17928)
    assert schema.meta["people_without_availability"] == []


def test_references_resolve(schema):
    people = {p.person_id for p in schema.people}
    slots = {s.slot_id for s in schema.slots}
    for row in [*schema.assignments, *schema.availability]:
        assert row.person_id in people and row.slot_id in slots


def test_status_distribution(schema):
    assert Counter(a.status.value for a in schema.assignments) == {
        "assigned": 8016, "unassigned": 5706, "unavailable": 2049,
        "break": 1970, "standby": 187}


def test_out_of_scope_assignments(schema):
    """残る117件は、準備日のタスクが1日目の早朝などに現れているもの。"""
    scope = {t.task_id for t in schema.tasks}
    out = [a for a in schema.assignments if a.task_id and a.task_id not in scope]
    assert len(out) == 117


def test_in_scope_name_resolves_to_in_scope_id(schema):
    ids = {t.name: t.task_id for t in schema.tasks}
    assert len(ids) == len(schema.tasks) == 130
    assert ids["駐車場管理"] == "T133"
    for a in schema.assignments:
        if a.status.value == "assigned" and a.raw in ids:
            assert a.task_id == ids[a.raw]


def test_role_totals(schema):
    assert sum(p.is_current_lead for p in schema.people) == 18
    assert sum(p.is_alumni_lead for p in schema.people) == 2
    assert sum(p.is_next_lead for p in schema.people) == 1
    assert Counter(r for p in schema.people for r in p.role) == {
        "委員長": 1, "副委員長": 2, "局長": 5, "副局長": 6, "部門長": 5}


def test_affiliations_have_no_role(schema):
    for p in schema.people:
        assert not [a for a in p.affiliations if re.search(r"(委員長|局長|部門長)$", a)]


@pytest.mark.skipif(not EXPECTED_ROLES.exists(), reason="実名の期待値がない")
def test_roles_by_name(schema):
    expected = json.loads(EXPECTED_ROLES.read_text(encoding="utf-8"))
    assert {p.name: p.role for p in schema.people if p.role} == expected
