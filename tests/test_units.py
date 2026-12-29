"""実データなしで動く単体テスト。名前はすべて架空。"""

import pytest

from seeft_normalize.assignments import build_task_name_index, pick_task
from seeft_normalize.availability import apply_shift_absences, normalize_availability
from seeft_normalize.persons import _parse_affiliations, _parse_roles, role_pattern
from seeft_normalize.schema import Assignment, Availability, Person, Task
from seeft_normalize.source import Issues, load_format

ROLES = role_pattern(["総務局", "渉外局"])


def parse(dept=None, remark=None):
    affiliations, tokens = _parse_affiliations(dept, ROLES)
    return affiliations, _parse_roles(remark, tokens, ROLES, 44)


@pytest.mark.parametrize("dept, affiliations, role", [
    ("局長", [], ["局長"]),
    ("副委員長", [], ["副委員長"]),
    ("渉外局長", [], ["局長"]),
    ("渉外副局長", [], ["副局長"]),
    ("副局長,SeeFT", ["SeeFT"], ["副局長"]),
])
def test_role_in_department_column(dept, affiliations, role):
    got, roles = parse(dept=dept)
    assert got == affiliations
    assert roles["role"] == role
    assert roles["is_current_lead"]


@pytest.mark.parametrize("dept", ["渉外局窓口部門", "校内装飾部門", "GM2", "アドバイザー部門"])
def test_ordinary_department_is_not_a_role(dept):
    affiliations, roles = parse(dept=dept)
    assert affiliations == [dept]
    assert roles["role"] == []
    assert not roles["is_current_lead"]


@pytest.mark.parametrize("token, current, alumni, next_", [
    ("局長", True, False, False),
    ("44th局長", True, False, False),
    ("43rd局長", False, True, False),
    ("45th局長", False, False, True),
])
@pytest.mark.parametrize("column", ["dept", "remark"])
def test_year_prefix(column, token, current, alumni, next_):
    _, roles = parse(**{column: token})
    assert (roles["is_current_lead"], roles["is_alumni_lead"], roles["is_next_lead"]) \
        == (current, alumni, next_)


def test_same_role_in_both_columns_is_not_duplicated():
    _, roles = parse(dept="局長", remark="局長、部門長")
    assert roles["role"] == ["局長", "部門長"]


def test_scope_task_wins_over_later_day_with_same_name():
    day1 = Task(task_id="T001", name="駐車場管理", day="1日目")
    prep = Task(task_id="T000", name="カメラ設置", day="準備日")
    day2 = Task(task_id="T002", name="駐車場管理", day="2日目")
    index = build_task_name_index([day1], [prep, day1, day2])
    assert index == {"駐車場管理": [day1], "カメラ設置": [prep]}


@pytest.mark.parametrize("time, task, sure", [
    ("08:00", "朝", True),       # その時刻にやっているもの
    ("10:00", "短い", False),    # 2つとも当てはまるので、短いほう
    ("09:30", "長い", True),     # 人数の書いていない「未定」より優先するが、時刻では決められない
    ("20:00", "朝", False)])     # どれも当てはまらないので、いちばん短いもの
def test_same_name_is_told_apart_by_time(time, task, sure):
    make = lambda i, a, b, n=2: Task(task_id=i, name="院講管理", day="2日目", start_time=a, end_time=b, min_staff=n)
    tasks = [make("朝", "08:00", "09:00"), make("長い", "09:00", "18:00"), make("短い", "10:00", "16:00")]
    if task == "長い":
        tasks.append(make("未定", "09:00", "10:00", None))
        sure = False
    picked, certain = pick_task(build_task_name_index(tasks, tasks)["院講管理"], time)
    assert (picked.task_id, certain) == (task, sure)


def test_backfill_pads_hour_before_lookup(tmp_path):
    csv = tmp_path / "shift.csv"
    times = [f"{h}:{m:02d}" for h in range(6, 24) for m in (0, 15, 30, 45)]
    csv.write_text(f"注意書き\n名前,{','.join(times)}\n架空 太郎,不可\n", encoding="utf-8")
    person = Person(person_id="P001", name="架空 太郎", bureau="総務局")
    out = normalize_availability(
        [], [person], "1日目", load_format(), Issues(),
        backfill_names=["架空　太郎"], backfill_shift_csv=csv)
    by_slot = {a.slot_id: a.available for a in out}
    assert by_slot["1日目_00"] is False
    assert by_slot["1日目_16"] is True


def test_absence_written_only_in_the_shift():
    def rows(pid, statuses):
        return [Assignment(person_id=pid, slot_id=str(i), status=s, task_id=None,
                           raw="露店" if s == "unavailable" else None)
                for i, s in enumerate(statuses)]
    shift = rows("出勤", ["break", "unavailable", "unassigned"]) \
        + rows("不参加", ["unavailable", "unavailable", "unassigned"]) \
        + rows("空欄", ["unassigned"] * 3)
    av = [Availability(person_id=p, slot_id=str(i), available=True)
          for p in ("出勤", "不参加", "空欄") for i in range(3)]
    assert apply_shift_absences(av, shift) == 4
    assert [a.available for a in av] == [True, False, True] + [False] * 3 + [True] * 3
    assert av[1].reason == "シフト本体: 露店" and av[5].reason == "シフト本体: 不参加"
