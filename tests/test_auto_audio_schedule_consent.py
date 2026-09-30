from __future__ import annotations

import sqlite3

import pytest

from services import auto_audio_entitlement as entitlement


class FakeDb:
    def __init__(self, row_or_rows=None, *, error=None):
        self.row_or_rows = row_or_rows
        self.error = error
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, query, *_args, **_kwargs):
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return self

    def fetchall(self):
        return self.row_or_rows

    def fetchone(self):
        return self.row_or_rows


def test_explicit_schedule_bulk_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    assert entitlement.configured_user_ids("night") == []
    assert entitlement.token_scheduled_user_ids("night") == []
    assert entitlement.eligible_user_ids("night") == []

    morning = FakeDb([(1,), (2,)])
    monkeypatch.setattr(entitlement, "db", lambda: morning)
    assert entitlement.configured_user_ids("morning") == [1, 2]
    assert "work_time" in morning.queries[0]

    evening = FakeDb([(3,), (4,)])
    monkeypatch.setattr(entitlement, "db", lambda: evening)
    assert entitlement.configured_user_ids("evening") == [3, 4]
    assert "home_time" in evening.queries[0]

    token_morning = FakeDb([(5,), (6,)])
    monkeypatch.setattr(entitlement, "db", lambda: token_morning)
    assert entitlement.token_scheduled_user_ids("morning") == [5, 6]
    assert "morning_only" in token_morning.queries[0]

    token_evening = FakeDb([(7,), (8,)])
    monkeypatch.setattr(entitlement, "db", lambda: token_evening)
    assert entitlement.token_scheduled_user_ids("evening") == [7, 8]
    assert "evening_only" in token_evening.queries[0]


def test_explicit_schedule_queries_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        entitlement,
        "db",
        lambda: FakeDb(error=sqlite3.DatabaseError("schedule")),
    )
    assert entitlement.configured_user_ids("morning") == []
    assert entitlement.token_scheduled_user_ids("evening") == []


def test_slot_time_policy_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entitlement, "token_economy_enabled", lambda: True)
    monkeypatch.setattr(entitlement, "enforcement_mode", lambda: "hard")

    def use_row(work_time, home_time, mode):
        monkeypatch.setattr(
            entitlement,
            "db",
            lambda: FakeDb({
                "work_time": work_time,
                "home_time": home_time,
                "delivery_mode": mode,
            }),
        )

    monkeypatch.setattr(entitlement, "db", lambda: FakeDb(None))
    assert entitlement.slot_time_for_user(1, "morning") is None

    monkeypatch.setattr(
        entitlement,
        "db",
        lambda: FakeDb(error=sqlite3.OperationalError("schedule")),
    )
    assert entitlement.slot_time_for_user(1, "evening") is None

    use_row(None, "19:30", "both")
    assert entitlement.slot_time_for_user(2, "morning") is None

    use_row("08:30", "19:30", "paused")
    assert entitlement.slot_time_for_user(3, "morning") is None

    use_row("08:30", "19:30", "morning_only")
    assert entitlement.slot_time_for_user(4, "morning") == "08:30"
    assert entitlement.slot_time_for_user(4, "evening") is None

    use_row("08:30", "19:30", "evening_only")
    assert entitlement.slot_time_for_user(5, "morning") is None
    assert entitlement.slot_time_for_user(5, "evening") == "19:30"

    use_row("08:30", "19:30", "both")
    assert entitlement.slot_time_for_user(6, "morning") == "08:30"
    assert entitlement.slot_time_for_user(6, "evening") == "19:30"

    use_row("08:30", "19:30", None)
    assert entitlement.slot_time_for_user(7, "morning") == "08:30"
    assert entitlement.slot_time_for_user(7, "evening") is None

    use_row(None, "19:30", "single_daily")
    assert entitlement.slot_time_for_user(8, "evening") == "19:30"

    monkeypatch.setattr(entitlement, "token_economy_enabled", lambda: False)
    use_row("07:15", "18:45", "paused")
    assert entitlement.slot_time_for_user(9, "morning") == "07:15"
    assert entitlement.slot_time_for_user(9, "evening") == "18:45"
