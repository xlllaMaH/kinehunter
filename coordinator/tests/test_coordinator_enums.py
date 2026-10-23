import re
from enum import StrEnum

import pytest
from coordinator.domain.enums import EventLevel, OperationResult, RoleName


def test_roles_match_plan() -> None:
    assert [r.value for r in RoleName] == ["viewer", "operator", "admin"]


def test_event_levels_and_results() -> None:
    assert [level.value for level in EventLevel] == ["debug", "info", "warning", "error"]
    assert [r.value for r in OperationResult] == ["success", "failure", "denied"]


@pytest.mark.parametrize("enum", [RoleName, EventLevel, OperationResult])
def test_values_are_lowercase_unique_strings(enum: type[StrEnum]) -> None:
    values = [m.value for m in enum]
    assert len(values) == len(set(values))
    assert all(re.fullmatch(r"[a-z]+(_[a-z]+)*", v) for v in values)
