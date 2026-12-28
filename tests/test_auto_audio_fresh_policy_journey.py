"""Scheduled paid PRE must respect policy writes made after bulk discovery."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from services import auto_audio, delivery_preferences as preferences, mood_text_flow_core
from services.accounts.merge import apply_account_merge
from services.audio_anchor import AnchoredAudio
from services.db import db, was_delivered
from services.idempotency_keys import for_pre_score
from services.messenger.outbound import SenderRegistry
from services.messenger.preferences import record_channel_identity
from services.mood import get_session
from services.mood_text_flow import complete_post_score_and_send_next, complete_pre_score_and_send
from services.practice_tokens import get_wallet, grant_tokens, set_delivery_mode

pytestmark = pytest.mark.usefixtures("isolated_job_db")
BASE = datetime(2026, 12, 27, 8, 31, tzinfo=timezone.utc)
UID = 753100


class RecordingSender:
    def __init__(self):
        self.texts = []
        self.audios = []

    async def send_text(self, external_user_id, text, **kwargs):
        self.texts.append((external_user_id, text, kwargs))
        return {"message_id": "synthetic-text"}

    async def send_audio_file(self, external_user_id, path, **kwargs):
        self.audios.append((external_user_id, path, kwargs))
        return {"message_id": "synthetic-audio"}


class RecordingBot:
    def __init__(self):
        self.texts = []

    async def send_message(self, chat_id, text, **kwargs):
        self.texts.append((chat_id, text, kwargs))
        return {"message_id": 713}


def seed_listener(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_ECONOMY_ENABLED", "1")
    monkeypatch.setenv("TOKEN_ENFORCEMENT_MODE", "hard")
    clock = [BASE]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(auto_audio, "datetime", Clock)
    monkeypatch.setattr(auto_audio, "_AUTO_AUDIO_TELEMETRY_LAST_EMITTED", {})
    with db() as conn:
        conn.execute("INSERT INTO users(user_id,work_time,home_time) VALUES(?,?,?)",
                     (UID, "08:30", "19:30"))
    record_channel_identity(UID, "max", "753102")
    record_channel_identity(UID, "vk", "753103")
    preferences.set_user_timezone(UID, "UTC")
    preferences.set_slot_channel(UID, "morning", "max")
    set_delivery_mode(UID, "morning_only")
    grant_tokens(UID, package_id="practice_start_7", amount=3, provider="probe",
                 provider_payment_id="fresh-auto-policy-listener", source="hermetic_test")
    path = tmp_path / "01.ogg"
    path.write_bytes(b"synthetic hermetic audio")
    anchored = AnchoredAudio(1, path, "Утро")
    monkeypatch.setattr(auto_audio, "pick_for_slot", lambda slot, idx: anchored)
    monkeypatch.setattr(mood_text_flow_core, "get_by_anchor",
                        lambda anchor: anchored if anchor == 1 else None)
    monkeypatch.setattr(mood_text_flow_core, "ensure_max_opus_file", lambda file: file)
    monkeypatch.setattr(mood_text_flow_core, "ensure_vk_opus_file", lambda file: file)
    max_sender, vk_sender = RecordingSender(), RecordingSender()
    return clock, RecordingBot(), SenderRegistry(max=max_sender, vk=vk_sender), anchored


def candidate(now):
    selected = [item for item in auto_audio._collect_due_candidates(now)
                if item["uid"] == UID and item["slot"] == "morning"]
    assert len(selected) == 1
    return selected[0]


def session_ids():
    with db() as conn:
        return [int(row[0]) for row in conn.execute(
            "SELECT id FROM mood_sessions WHERE user_id=? ORDER BY id", (UID,)
        ).fetchall()]


def pre_key(now=BASE):
    return for_pre_score(UID, now.date().isoformat(), "morning")


def assert_no_pre(bot, senders):
    assert bot.texts == []
    assert senders.max.texts == []
    assert senders.vk.texts == []
    assert not was_delivered(UID, "work", "pre_score", pre_key())
    assert not was_delivered(UID, "work", "pre_score_lock", pre_key())
    assert not was_delivered(UID, "journey", "pre_prompt_lock", "active")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["pause", "cadence", "invalid_cadence", "time", "removed", "quiet",
                                    "channel", "timezone", "balance", "midnight"])
async def test_queued_candidate_cannot_send_obsolete_policy(monkeypatch, tmp_path, change):
    clock, bot, senders, _ = seed_listener(monkeypatch, tmp_path)
    stale = candidate(BASE)
    if change == "pause":
        set_delivery_mode(UID, "paused")
    elif change == "cadence":
        set_delivery_mode(UID, "evening_only")
    elif change == "invalid_cadence":
        with db() as conn:
            conn.execute("UPDATE user_practice_preferences SET delivery_mode=? WHERE user_id=?",
                         ("corrupt_fixture", UID))
    elif change in {"time", "removed"}:
        with db() as conn:
            conn.execute("UPDATE users SET work_time=? WHERE user_id=?",
                         ("12:00" if change == "time" else None, UID))
    elif change == "quiet":
        preferences.set_quiet_hours(UID, "08:00", "09:00")
    elif change == "channel":
        preferences.set_slot_channel(UID, "morning", "vk")
    elif change == "timezone":
        preferences.set_user_timezone(UID, "America/New_York")
    elif change == "balance":
        # Spend/renewal/refund state may change after the queue snapshot.
        # This is isolated fixture data; do not invoke a payment/provider.
        with db() as conn:
            conn.execute("UPDATE practice_wallets SET available_tokens=0 WHERE user_id=?", (UID,))
    elif change == "midnight":
        clock[0] += timedelta(days=1)
    await auto_audio._process_due_candidate(bot, stale, now_utc=BASE, senders=senders)
    assert_no_pre(bot, senders)
    assert session_ids() == []
    if change == "channel":
        fresh = candidate(BASE)
        await auto_audio._process_due_candidate(bot, fresh, now_utc=BASE, senders=senders)
        await auto_audio._process_due_candidate(bot, fresh, now_utc=BASE, senders=senders)
        assert [row[0] for row in senders.vk.texts] == ["753103"]
        assert senders.max.texts == []
        assert len(session_ids()) == 1
        assert was_delivered(UID, "work", "pre_score", pre_key())


@pytest.mark.asyncio
async def test_pause_between_session_creation_and_send_preserves_exact_paid_journey(monkeypatch, tmp_path):
    _, bot, senders, anchored = seed_listener(monkeypatch, tmp_path)
    selected = candidate(BASE)
    create = auto_audio.create_session
    created = []

    def create_then_pause(*args, **kwargs):
        sid = create(*args, **kwargs)
        created.append(sid)
        set_delivery_mode(UID, "paused")
        return sid

    monkeypatch.setattr(auto_audio, "create_session", create_then_pause)
    await auto_audio._process_due_candidate(bot, selected, now_utc=BASE, senders=senders)
    assert_no_pre(bot, senders)
    assert session_ids() == created and len(created) == 1
    wallet = get_wallet(UID)
    assert (wallet.available_tokens, wallet.used_tokens, wallet.reserved_tokens) == (3, 0, 0)
    set_delivery_mode(UID, "morning_only")
    await auto_audio._process_due_candidate(bot, candidate(BASE), now_utc=BASE, senders=senders)
    await auto_audio._process_due_candidate(bot, candidate(BASE), now_utc=BASE, senders=senders)
    assert session_ids() == created
    assert [row[0] for row in senders.max.texts] == ["753102"]
    assert was_delivered(UID, "work", "pre_score", pre_key())
    assert get_wallet(UID) == wallet
    sid = created[0]
    result = await complete_pre_score_and_send(UID, platform="max", score=-2,
                                               senders=senders, session_id=sid)
    assert result.ok
    duplicate = await complete_pre_score_and_send(UID, platform="max", score=-2,
                                                  senders=senders, session_id=sid)
    assert duplicate.ok
    assert [(row[0], row[1]) for row in senders.max.audios] == [("753102", anchored.path)]
    post = await complete_post_score_and_send_next(UID, platform="max", score=3,
                                                   senders=senders, session_id=sid)
    assert post.ok
    complete = get_session(sid)
    assert complete is not None
    assert (complete.pre_score, complete.post_score, complete.audio_sent) == (-2, 3, 1)
    wallet = get_wallet(UID)
    assert (wallet.available_tokens, wallet.used_tokens, wallet.reserved_tokens) == (2, 1, 0)


@pytest.mark.asyncio
async def test_linked_telegram_route_uses_external_identity_not_canonical_account(monkeypatch, tmp_path):
    _, bot, senders, _ = seed_listener(monkeypatch, tmp_path)
    telegram_identity = 753104
    record_channel_identity(telegram_identity, "telegram", str(telegram_identity))
    apply_account_merge(UID, [telegram_identity], reason="hermetic-linked-delivery")
    preferences.set_slot_channel(UID, "morning", "telegram")
    selected = candidate(BASE)
    await auto_audio._process_due_candidate(bot, selected, now_utc=BASE, senders=senders)
    assert [row[0] for row in bot.texts] == [telegram_identity]
    assert senders.max.texts == [] and senders.vk.texts == []
    assert len(session_ids()) == 1
    assert was_delivered(UID, "work", "pre_score", pre_key())


def test_independent_linked_settings_writes_do_not_erase_each_other(monkeypatch):
    # Force the old implementation's read/modify/write to capture the same old
    # row in both threads. The canonical atomic upsert no longer reads it.
    preferences.set_slot_channel(UID, "morning", "max")
    old_read = preferences.get_delivery_preferences
    outdated_reads = Barrier(2)
    started = Barrier(2)

    def synchronized_old_read(uid):
        value = old_read(uid)
        outdated_reads.wait(timeout=5)
        return value

    def change(callback, *args):
        started.wait(timeout=5)
        return callback(*args)

    with monkeypatch.context() as patch:
        patch.setattr(preferences, "get_delivery_preferences", synchronized_old_read)
        with ThreadPoolExecutor(max_workers=2) as pool:
            tz = pool.submit(change, preferences.set_user_timezone, UID, "Europe/Moscow")
            quiet = pool.submit(change, preferences.set_quiet_hours, UID, "22:00", "07:00")
            assert tz.result(timeout=10) == "Europe/Moscow"
            assert quiet.result(timeout=10) == ("22:00", "07:00")
    state = preferences.get_delivery_preferences(UID)
    assert state.timezone == "Europe/Moscow"
    assert (state.quiet_hours_enabled, state.quiet_start, state.quiet_end) == (True, "22:00", "07:00")
    assert state.morning_channel == "max"
    preferences.set_slot_channel(UID, "morning", None)
    preferences.clear_quiet_hours(UID)
    state = preferences.get_delivery_preferences(UID)
    assert state.timezone == "Europe/Moscow"
    assert state.morning_channel is None
    assert (state.quiet_hours_enabled, state.quiet_start, state.quiet_end) == (False, None, None)


@pytest.mark.asyncio
async def test_invalid_private_telegram_route_is_abandoned_before_session(monkeypatch, tmp_path):
    _, bot, senders, _ = seed_listener(monkeypatch, tmp_path)
    record_channel_identity(UID, "telegram", "@not_a_private_numeric_id")
    preferences.set_slot_channel(UID, "morning", "telegram")
    await auto_audio._process_due_candidate(bot, candidate(BASE), now_utc=BASE, senders=senders)
    assert_no_pre(bot, senders)
    assert session_ids() == []


def test_strict_point_entitlement_matches_legacy_bulk_source(monkeypatch):
    from services.auto_audio_entitlement import eligible_user_ids, has_current_auto_entitlement
    from services.subscription import grant

    monkeypatch.setenv("TOKEN_ECONOMY_ENABLED", "0")
    with db() as conn:
        conn.execute("INSERT INTO users(user_id,work_time,home_time) VALUES(?,?,?)",
                     (UID, "08:30", "19:30"))
    grant(UID, "morning", 2, source="hermetic_test")
    assert UID in eligible_user_ids("morning")
    assert has_current_auto_entitlement(UID, "morning")
    assert UID not in eligible_user_ids("evening")
    assert not has_current_auto_entitlement(UID, "evening")
    with db() as conn:
        conn.execute("UPDATE subscriptions SET status='inactive' WHERE user_id=?", (UID,))
    assert UID not in eligible_user_ids("morning")
    assert not has_current_auto_entitlement(UID, "morning")


def test_point_entitlement_read_failure_is_closed_even_in_soft_mode(monkeypatch):
    import sqlite3
    from services import auto_audio_entitlement

    monkeypatch.setenv("TOKEN_ECONOMY_ENABLED", "1")
    monkeypatch.setenv("TOKEN_ENFORCEMENT_MODE", "soft")

    def fail():
        raise sqlite3.DatabaseError("isolated read error")

    monkeypatch.setattr(auto_audio_entitlement, "db", fail)
    assert not auto_audio_entitlement.has_current_auto_entitlement(UID, "morning")
    assert not auto_audio_entitlement.has_current_auto_entitlement(UID, "night")
