from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services import auto_audio


@pytest.fixture(autouse=True)
def _isolate_global_pre_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto_audio, "find_pending_paid_session", lambda *_args: None)
    monkeypatch.setattr(auto_audio, "unmark_delivery", lambda *_args: None)
    # These are narrow mocked lock/transport tests. The live policy fence is
    # exercised with real seeded SQLite/PostgreSQL in the fresh-policy journey.
    monkeypatch.setattr(auto_audio, "_candidate_is_current", lambda *_args: True)


def _candidate(uid: int = 1) -> auto_audio.DueCandidate:
    return {
        "uid": uid,
        "slot": "morning",
        "policy": SimpleNamespace(
            blocked_by_quiet_hours=False,
            timezone="UTC",
            preferred_channel="max",
            resolved_channel="max",
            next_allowed_at=None,
            fallback_used=False,
        ),
        "hm": "08:30",
        "scheduled_now": True,
    }


@pytest.mark.asyncio
async def test_auto_audio_keeps_short_recovery_lock_after_transport_os_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[tuple[int, str, str]] = []
    events: list[tuple[str, dict]] = []

    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor="a1"))
    monkeypatch.setattr(auto_audio, "_pending_auto_session", lambda *_args: None)
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(acquired=True, stale_reclaimed=False, reason=""),
    )
    monkeypatch.setattr(auto_audio, "create_session", lambda *_args, **_kwargs: 10)

    async def fail_send(*_args, **_kwargs) -> None:
        raise OSError("provider response with secret=must-not-be-recorded")

    async def release(uid: int, kind: str, scheduled_at: str) -> None:
        released.append((uid, kind, scheduled_at))

    monkeypatch.setattr(auto_audio, "_send_pre_prompt", fail_send)
    monkeypatch.setattr(auto_audio, "_unmark_pre_score_lock", release)
    monkeypatch.setattr(
        auto_audio,
        "log_event",
        lambda _uid, name, meta: events.append((name, dict(meta))),
    )

    await auto_audio._process_due_candidate(
        object(),
        _candidate(),
        now_utc=auto_audio.datetime(2026, 7, 20, 8, 31, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )

    assert released == []
    assert events[-1][0] == "auto_audio_error"
    assert events[-1][1]["error_type"] == "OSError"
    assert "must-not-be-recorded" not in str(events)


@pytest.mark.asyncio
async def test_auto_audio_keeps_recovery_lock_and_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[int] = []

    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor="a1"))
    monkeypatch.setattr(auto_audio, "_pending_auto_session", lambda *_args: None)
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(acquired=True, stale_reclaimed=False, reason=""),
    )
    monkeypatch.setattr(auto_audio, "create_session", lambda *_args, **_kwargs: 10)

    async def cancelled(*_args, **_kwargs) -> None:
        raise asyncio.CancelledError

    async def release(uid: int, _kind: str, _scheduled_at: str) -> None:
        released.append(uid)

    monkeypatch.setattr(auto_audio, "_send_pre_prompt", cancelled)
    monkeypatch.setattr(auto_audio, "_unmark_pre_score_lock", release)
    monkeypatch.setattr(auto_audio, "log_event", lambda *_args, **_kwargs: None)

    with pytest.raises(asyncio.CancelledError):
        await auto_audio._process_due_candidate(
            object(),
            _candidate(),
            now_utc=auto_audio.datetime(2026, 7, 20, 8, 31, tzinfo=auto_audio.timezone.utc),
            senders=SimpleNamespace(),
        )

    assert released == []


@pytest.mark.asyncio
async def test_auto_audio_worker_pool_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTO_AUDIO_WORKERS", "2")
    active = 0
    max_active = 0
    processed: list[int] = []
    lock = asyncio.Lock()

    async def fake_process(_bot, item, *, now_utc, senders) -> None:
        nonlocal active, max_active
        assert now_utc.tzinfo is not None
        assert senders is not None
        async with lock:
            active += 1
            max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        processed.append(int(item["uid"]))
        async with lock:
            active -= 1

    monkeypatch.setattr(auto_audio, "_process_due_candidate", fake_process)
    candidates = [_candidate(uid) for uid in range(1, 7)]

    await auto_audio._run_candidate_workers(
        object(),
        candidates,
        now_utc=auto_audio.datetime.now(auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )

    assert sorted(processed) == list(range(1, 7))
    assert max_active == 2


def test_pending_auto_session_helper_is_fail_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class Conn:
        def __init__(self, row):
            self.row = row

        def execute(self, query, params):
            assert "mood_sessions" in query
            assert "audio_sent=0" in query
            assert "COALESCE(audio_sent,0)" not in query
            assert params == (1, 7)
            return Result(self.row)

    class DbCtx:
        def __init__(self, row):
            self.conn = Conn(row)

        def __enter__(self):
            return self.conn

        def __exit__(self, *_args):
            return False

    row = {"id": 41, "pre_score": None}
    monkeypatch.setattr(auto_audio, "db", lambda: DbCtx(row))
    assert auto_audio._pending_auto_session(1, 7) == {"id": 41, "pre_score": None}
    assert auto_audio._has_pending_auto_session(1, 7) is True

    monkeypatch.setattr(auto_audio, "db", lambda: DbCtx(None))
    assert auto_audio._pending_auto_session(1, 7) is None
    assert auto_audio._has_pending_auto_session(1, 7) is False
    assert auto_audio._pending_auto_session(1, "not-an-anchor") is None

    class BrokenDb:
        def __enter__(self):
            raise auto_audio.sqlite3.OperationalError("db unavailable")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(auto_audio, "db", BrokenDb)
    assert auto_audio._pending_auto_session(1, 7) is None


@pytest.mark.asyncio
async def test_auto_audio_resumes_existing_session_when_pre_prompt_was_not_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_sessions: list[int] = []
    marked: list[tuple] = []
    released: list[int] = []

    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor=7))
    monkeypatch.setattr(
        auto_audio,
        "_pending_auto_session",
        lambda *_args: {"id": 77, "pre_score": None},
    )
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(
            acquired=True, stale_reclaimed=False, reason=""
        ),
    )
    monkeypatch.setattr(
        auto_audio,
        "create_session",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must resume existing session, not create another")
        ),
    )

    async def send_prompt(_bot, _uid, *, session_id, channel, senders) -> None:
        assert channel == "max"
        assert senders is not None
        sent_sessions.append(int(session_id))

    async def release(uid: int, _kind: str, _scheduled_at: str) -> None:
        released.append(uid)

    monkeypatch.setattr(auto_audio, "_send_pre_prompt", send_prompt)
    monkeypatch.setattr(
        auto_audio,
        "mark_delivery_once",
        lambda *args: marked.append(args) or True,
    )
    monkeypatch.setattr(auto_audio, "_unmark_pre_score_lock", release)
    monkeypatch.setattr(auto_audio, "log_event", lambda *_args, **_kwargs: None)

    await auto_audio._process_due_candidate(
        object(),
        _candidate(),
        now_utc=auto_audio.datetime(2026, 9, 25, 8, 31, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )

    assert sent_sessions == [77]
    assert len(marked) == 1
    assert released == [1]


@pytest.mark.asyncio
async def test_auto_audio_pre_scored_unsent_session_is_not_reprompted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor=7))
    monkeypatch.setattr(
        auto_audio,
        "_pending_auto_session",
        lambda *_args: {"id": 77, "pre_score": 3},
    )
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(acquired=True, stale_reclaimed=False, reason=""),
    )
    monkeypatch.setattr(
        auto_audio,
        "_send_pre_prompt",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must not send duplicate PRE prompt")
        ),
    )

    await auto_audio._process_due_candidate(
        object(),
        _candidate(),
        now_utc=auto_audio.datetime(2026, 9, 25, 8, 31, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )


@pytest.mark.asyncio
async def test_auto_audio_final_marker_skip_does_not_emit_event_storm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor=7))
    monkeypatch.setattr(auto_audio, "_pending_auto_session", lambda *_args: None)
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: True)
    monkeypatch.setattr(auto_audio, "acquire_delivery_lock", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not lock")))
    monkeypatch.setattr(auto_audio, "log_event", lambda _uid, name, meta: events.append((name, dict(meta))))

    await auto_audio._process_due_candidate(
        object(),
        _candidate(),
        now_utc=auto_audio.datetime(2026, 8, 27, 20, 0, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )

    assert events == []


@pytest.mark.asyncio
async def test_auto_audio_integrity_race_becomes_quiet_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending_checks = iter([None, {"id": 9, "pre_score": None}])
    released: list[int] = []
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor=7))
    monkeypatch.setattr(auto_audio, "_pending_auto_session", lambda *_args: next(pending_checks))
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(acquired=True, stale_reclaimed=False, reason=""),
    )

    def duplicate_insert(*_args, **_kwargs):
        raise auto_audio.sqlite3.IntegrityError("pending session already exists")

    async def release(uid: int, _kind: str, _scheduled_at: str) -> None:
        released.append(uid)

    monkeypatch.setattr(auto_audio, "create_session", duplicate_insert)
    monkeypatch.setattr(auto_audio, "_unmark_pre_score_lock", release)
    monkeypatch.setattr(auto_audio, "log_event", lambda _uid, name, meta: events.append((name, dict(meta))))

    await auto_audio._process_due_candidate(
        object(),
        _candidate(),
        now_utc=auto_audio.datetime(2026, 8, 27, 20, 0, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )

    assert released == []
    assert events == []


@pytest.mark.asyncio
async def test_auto_audio_unexpected_integrity_error_remains_observable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending_checks = iter([None, None])
    released: list[int] = []
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor=7))
    monkeypatch.setattr(auto_audio, "_pending_auto_session", lambda *_args: next(pending_checks))
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(acquired=True, stale_reclaimed=False, reason=""),
    )

    def unexpected_integrity_error(*_args, **_kwargs):
        raise auto_audio.sqlite3.IntegrityError("unrelated integrity failure")

    async def release(uid: int, _kind: str, _scheduled_at: str) -> None:
        released.append(uid)

    monkeypatch.setattr(auto_audio, "create_session", unexpected_integrity_error)
    monkeypatch.setattr(auto_audio, "_unmark_pre_score_lock", release)
    monkeypatch.setattr(auto_audio, "log_event", lambda _uid, name, meta: events.append((name, dict(meta))))

    await auto_audio._process_due_candidate(
        object(),
        _candidate(),
        now_utc=auto_audio.datetime(2026, 8, 27, 20, 0, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )

    assert released == []
    assert events == [
        (
            "auto_audio_error",
            {"slot": "morning", "channel": "max", "error_type": "IntegrityError"},
        )
    ]


@pytest.mark.asyncio
async def test_auto_audio_duplicate_lock_telemetry_is_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict]] = []
    auto_audio._AUTO_AUDIO_TELEMETRY_LAST_EMITTED.clear()
    monkeypatch.setenv("AUTO_AUDIO_TELEMETRY_WINDOW_SEC", "3600")
    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda *_args: SimpleNamespace(anchor=7))
    monkeypatch.setattr(auto_audio, "_pending_auto_session", lambda *_args: None)
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(
            acquired=False,
            stale_reclaimed=False,
            reason="duplicate_fresh_lock",
        ),
    )
    monkeypatch.setattr(
        auto_audio,
        "log_event",
        lambda _uid, name, meta: events.append((name, dict(meta))),
    )

    for _ in range(2):
        await auto_audio._process_due_candidate(
            object(),
            _candidate(),
            now_utc=auto_audio.datetime(2026, 9, 23, 8, 31, tzinfo=auto_audio.timezone.utc),
            senders=SimpleNamespace(),
        )

    assert [name for name, _meta in events] == ["idempotency_skip"]
    auto_audio._AUTO_AUDIO_TELEMETRY_LAST_EMITTED.clear()


@pytest.mark.asyncio
async def test_evening_pre_is_suppressed_while_morning_session_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auto_audio, "get_index", lambda *_args: 0)
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda slot, *_args: SimpleNamespace(anchor=1 if slot == "morning" else 2))
    monkeypatch.setattr(auto_audio, "was_delivered", lambda *_args: False)
    monkeypatch.setattr(
        auto_audio,
        "acquire_delivery_lock",
        lambda *_args, **_kwargs: SimpleNamespace(acquired=True, stale_reclaimed=False, reason=""),
    )
    monkeypatch.setattr(
        auto_audio,
        "find_pending_paid_session",
        lambda *_args: SimpleNamespace(id=77, anchor_id=1, pre_score=None),
    )
    monkeypatch.setattr(
        auto_audio,
        "_send_pre_prompt",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not send another PRE scale")),
    )

    candidate = _candidate()
    candidate["slot"] = "evening"
    await auto_audio._process_due_candidate(
        object(),
        candidate,
        now_utc=auto_audio.datetime(2026, 9, 28, 19, 1, tzinfo=auto_audio.timezone.utc),
        senders=SimpleNamespace(),
    )
