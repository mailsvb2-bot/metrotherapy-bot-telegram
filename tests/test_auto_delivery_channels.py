from datetime import datetime, timezone

from services.db import db
from services.migrations import apply_all_migrations
from services.messenger.preferences import record_channel_identity
from services.messenger.text_ui import handle_incoming_text
import services.mood as mood
from services.mood import create_session, find_pending_paid_session
from services.auto_audio import _is_due_for_user
from services.auto_audio_entitlement import eligible_user_ids, slot_time_for_user
from services.mood_text_flow import parse_score_text, find_pending_pre_session_id


def _migrate():
    with db() as conn:
        apply_all_migrations(conn)


def test_parse_score_text_accepts_plain_number():
    assert parse_score_text('3') == 3
    assert parse_score_text('-10') == -10
    assert parse_score_text('11') is None
    assert parse_score_text('hello') is None


def test_handle_incoming_text_detects_pending_pre_score():
    _migrate()
    record_channel_identity(801, 'max', 'mx801')
    sid = create_session(801, kind='work', source='auto', day='2026-04-16', slot='morning', scheduled_at='2026-04-16:08:30', anchor_id=1)
    user_id, replies = handle_incoming_text(801, platform='max', external_user_id='mx801', text='4')
    assert sid
    assert user_id == 801
    assert replies[0].kind == 'auto_pre_score'
    assert replies[0].meta['score'] == '4'
    assert find_pending_pre_session_id(801) == sid


def test_is_due_for_user_uses_slot_time():
    _migrate()
    with db() as conn:
        conn.execute('INSERT OR REPLACE INTO users(user_id, work_time, home_time) VALUES(?,?,?)', (802, '08:30', '19:00'))
    due, tz_name, hm = _is_due_for_user(802, 'morning', datetime(2026, 4, 16, 8, 30, 1, tzinfo=timezone.utc))
    assert hm == '08:30'
    assert isinstance(tz_name, str)
    assert due in {True, False}


def test_is_due_for_user_respects_quiet_hours_block():
    _migrate()
    with db() as conn:
        conn.execute('INSERT OR REPLACE INTO users(user_id, work_time, home_time) VALUES(?,?,?)', (803, '08:30', '19:00'))
    from services.delivery_preferences import set_user_timezone, set_quiet_hours
    set_user_timezone(803, 'UTC')
    set_quiet_hours(803, '22:00', '09:00')
    due, tz_name, hm = _is_due_for_user(803, 'morning', datetime(2026, 4, 16, 8, 30, 1, tzinfo=timezone.utc))
    assert hm == '08:30'
    assert tz_name == 'UTC'
    assert due is False


def test_auto_audio_does_not_invent_default_time_without_user_schedule(monkeypatch):
    _migrate()
    monkeypatch.setenv("TOKEN_ECONOMY_ENABLED", "1")
    monkeypatch.setenv("TOKEN_ENFORCEMENT_MODE", "hard")
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO users(user_id, work_time, home_time) VALUES(?,?,?)",
            (804, None, None),
        )
        conn.execute(
            "INSERT OR REPLACE INTO practice_wallets(user_id, available_tokens, reserved_tokens, used_tokens) "
            "VALUES(?,?,?,?)",
            (804, 3, 0, 0),
        )

    assert slot_time_for_user(804, "morning") is None
    assert slot_time_for_user(804, "evening") is None
    due, _tz_name, hm = _is_due_for_user(
        804,
        "evening",
        datetime(2026, 4, 16, 19, 30, 1, tzinfo=timezone.utc),
    )
    assert due is False
    assert hm is None


def test_token_auto_audio_respects_explicit_delivery_mode(monkeypatch):
    _migrate()
    monkeypatch.setenv("TOKEN_ECONOMY_ENABLED", "1")
    monkeypatch.setenv("TOKEN_ENFORCEMENT_MODE", "hard")
    uid = 805
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO users(user_id, work_time, home_time) VALUES(?,?,?)",
            (uid, "08:30", "19:30"),
        )

    def set_mode(mode: str) -> None:
        with db() as conn:
            conn.execute(
                """
                INSERT INTO user_practice_preferences(user_id, delivery_mode, updated_at)
                VALUES(?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    delivery_mode=excluded.delivery_mode,
                    updated_at=CURRENT_TIMESTAMP
                """.strip(),
                (uid, mode),
            )

    set_mode("paused")
    assert slot_time_for_user(uid, "morning") is None
    assert slot_time_for_user(uid, "evening") is None

    set_mode("morning_only")
    assert slot_time_for_user(uid, "morning") == "08:30"
    assert slot_time_for_user(uid, "evening") is None

    set_mode("evening_only")
    assert slot_time_for_user(uid, "morning") is None
    assert slot_time_for_user(uid, "evening") == "19:30"

    set_mode("both")
    assert slot_time_for_user(uid, "morning") == "08:30"
    assert slot_time_for_user(uid, "evening") == "19:30"

    set_mode("single_daily")
    assert slot_time_for_user(uid, "morning") == "08:30"
    assert slot_time_for_user(uid, "evening") is None

    with db() as conn:
        conn.execute("UPDATE users SET work_time=NULL WHERE user_id=?", (uid,))
    assert slot_time_for_user(uid, "morning") is None
    assert slot_time_for_user(uid, "evening") == "19:30"



def test_scheduler_candidate_selection_requires_schedule_and_mode(monkeypatch):
    _migrate()
    monkeypatch.setenv("TOKEN_ECONOMY_ENABLED", "1")
    monkeypatch.setenv("TOKEN_ENFORCEMENT_MODE", "hard")

    no_time = 806
    paused = 807
    morning_only = 808
    evening_only = 809
    both = 810
    single_daily = 811

    with db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO users(user_id, work_time, home_time) VALUES(?,?,?)",
            [
                (no_time, None, None),
                (paused, "08:30", "19:30"),
                (morning_only, "08:30", "19:30"),
                (evening_only, "08:30", "19:30"),
                (both, "08:30", "19:30"),
                (single_daily, "08:30", "19:30"),
            ],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO practice_wallets(user_id, available_tokens, reserved_tokens, used_tokens) "
            "VALUES(?,?,?,?)",
            [(uid, 2, 0, 0) for uid in (no_time, paused, morning_only, evening_only, both, single_daily)],
        )
        conn.executemany(
            """
            INSERT INTO user_practice_preferences(user_id, delivery_mode, updated_at)
            VALUES(?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                delivery_mode=excluded.delivery_mode,
                updated_at=CURRENT_TIMESTAMP
            """.strip(),
            [
                (paused, "paused"),
                (morning_only, "morning_only"),
                (evening_only, "evening_only"),
                (both, "both"),
                (single_daily, "single_daily"),
            ],
        )

    morning = set(eligible_user_ids("morning"))
    evening = set(eligible_user_ids("evening"))

    assert no_time not in morning | evening
    assert paused not in morning | evening
    assert morning_only in morning and morning_only not in evening
    assert evening_only in evening and evening_only not in morning
    assert both in morning and both in evening
    assert single_daily in morning and single_daily not in evening

def test_pending_paid_session_expires_with_context_window(monkeypatch):
    _migrate()
    monkeypatch.setenv("MOOD_IMPLICIT_CONTEXT_MAX_AGE_HOURS", "24")
    sid = create_session(
        1801,
        kind="work",
        source="auto",
        day="2026-09-28",
        slot="morning",
        scheduled_at="d:1801:2026-09-28:morning:pre_score",
        anchor_id=1,
    )
    pending = find_pending_paid_session(1801)
    assert pending is not None
    assert pending.id == sid

    with db() as conn:
        conn.execute(
            "UPDATE mood_sessions SET created_at_utc=?, updated_at_utc=NULL WHERE id=?",
            ("2000-01-01T00:00:00+00:00", sid),
        )

    assert find_pending_paid_session(1801) is None
    with db() as conn:
        assert conn.execute("SELECT 1 FROM mood_sessions WHERE id=?", (sid,)).fetchone() is None

    replacement = create_session(
        1801,
        kind="work",
        source="settings",
        day="2026-09-29",
        slot="morning",
        scheduled_at="replacement",
        anchor_id=1,
    )
    assert replacement != sid


def test_retire_stale_pending_session_releases_reserved_token(monkeypatch):
    released = []

    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

    class Cursor:
        rowcount = 1

    class Conn:
        def __init__(self, result):
            self.result = result

        def execute(self, _query, _params):
            return self.result

    class Ctx:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            return self.conn

        def __exit__(self, *_args):
            return False

    contexts = iter(
        [
            Ctx(Conn(Result([{"id": 91}]))),
            Ctx(Conn(Result([{"reservation_id": "res-91"}]))),
            Ctx(Conn(Cursor())),
        ]
    )
    monkeypatch.setattr(mood, "db", lambda: next(contexts))

    import services.practice_tokens_access_core as token_core

    monkeypatch.setattr(
        token_core,
        "release_reservation",
        lambda reservation_id, *, reason: released.append((reservation_id, reason)) or True,
    )

    assert mood._retire_stale_pending_paid_sessions(1803, "2026-09-27T00:00:00+00:00") == 1
    assert released == [("res-91", "stale_pre_session_expired")]


def test_pending_paid_session_ignores_completed_audio(monkeypatch):
    _migrate()
    monkeypatch.setenv("MOOD_IMPLICIT_CONTEXT_MAX_AGE_HOURS", "168")
    sid = create_session(
        1802,
        kind="home",
        source="settings",
        day="2026-09-28",
        slot="evening",
        scheduled_at="settings",
        anchor_id=2,
    )
    with db() as conn:
        conn.execute("UPDATE mood_sessions SET audio_sent=1 WHERE id=?", (sid,))
    assert find_pending_paid_session(1802) is None
