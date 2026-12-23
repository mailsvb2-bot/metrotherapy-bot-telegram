from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from core import engine as engine_module
from handlers.text_input_parts import demo
from services.db import db
from services.db_writer import start_db_writer, stop_db_writer
from services import mood_text_flow_core
from services.messenger.audio_progress import confirm_pending_audio_delivery
from services.messenger.outbound import SenderRegistry
from services.messenger.preferences import record_channel_identity
from services.mood import get_session
from services.mood_text_flow import complete_pre_score_and_send, complete_post_score_and_send_next
from services.practice_tokens import get_wallet

pytestmark = pytest.mark.usefixtures("isolated_job_db")


class Message:
    def __init__(self, user_id, text):
        self.from_user = SimpleNamespace(id=user_id)
        self.text = text
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)


class State:
    def __init__(self):
        self.cleared = False

    async def get_data(self):
        return {"demo_kind": "work"}

    async def clear(self):
        self.cleared = True


@pytest.mark.asyncio
async def test_exclusive_trial_never_promises_a_disabled_scheduled_send(monkeypatch):
    monkeypatch.setattr(demo, "exclusive_candidate_enabled", lambda: True)
    msg, state = Message(812341, "23:56"), State()
    await demo.msg_demo_time(msg, state)
    assert state.cleared
    assert "отключена" in msg.answers[-1]
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_scheduled_demo_goes_from_time_input_through_real_due_queue_to_pre_score(monkeypatch, tmp_path):
    uid = 812342
    zone = ZoneInfo("Europe/Moscow")
    local = datetime(2026, 12, 22, 23, 55, 10, tzinfo=zone)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return local.astimezone(tz) if tz else local.replace(tzinfo=None)

    monkeypatch.setattr(demo, "datetime", Clock)
    monkeypatch.setattr(demo, "get_user_timezone", lambda user_id: "Europe/Moscow")
    monkeypatch.setattr(demo, "exclusive_candidate_enabled", lambda: False)
    record_channel_identity(uid, "telegram", str(uid))
    msg, state = Message(uid, "23:56"), State()
    await demo.msg_demo_time(msg, state)
    assert state.cleared
    assert "23:56" in msg.answers[-1] and "шкалу состояния" in msg.answers[-1]
    with db() as conn:
        row = conn.execute("SELECT job_type,run_at_utc FROM jobs WHERE user_id=?", (uid,)).fetchone()
        assert row["job_type"] == "demo_send"
        assert datetime.fromisoformat(row["run_at_utc"]) == local.replace(second=0) + timedelta(minutes=1)
    audio = tmp_path / "demo.mp3"
    audio.write_bytes(b"synthetic")
    monkeypatch.setattr(engine_module, "pick_demo_file", lambda kind: audio)
    # Only the clock and external messenger are simulated; the real engine,
    # durable queue, and demo-session creator process the due job.
    monkeypatch.setattr(engine_module, "utc_now_iso", lambda: local.replace(second=0).astimezone(ZoneInfo("UTC")).isoformat())
    monkeypatch.setenv("ENGINE_TICK_MIN_INTERVAL", "0")

    class Bot:
        def __init__(self):
            self.messages = []

        async def send_message(self, user_id, text, **kwargs):
            self.messages.append((user_id, text, kwargs))

    bot = Bot()
    engine = engine_module.Engine()
    start_db_writer()
    try:
        await engine.tick(bot)
        assert not bot.messages
        monkeypatch.setattr(engine_module, "utc_now_iso", lambda: (local.replace(second=0) + timedelta(minutes=1)).astimezone(ZoneInfo("UTC")).isoformat())
        await engine.tick(bot)
        assert len(bot.messages) == 1
        assert bot.messages[0][0] == uid and "Перед прослушиванием" in bot.messages[0][1]
        assert bot.messages[0][2]["reply_markup"] is not None
        await engine.tick(bot)
        assert len(bot.messages) == 1
    finally:
        await stop_db_writer()
    with db() as conn:
        row = conn.execute("SELECT done_at,last_error FROM jobs WHERE user_id=?", (uid,)).fetchone()
        assert row["done_at"] is not None and not row["last_error"]

    session_id = mood_text_flow_core.find_pending_pre_session_id(uid)
    assert session_id is not None
    monkeypatch.setattr(mood_text_flow_core, "pick_demo_file", lambda kind: audio)
    sends = []

    async def send_cached(_bot, chat_id, *, file_path, **kwargs):
        sends.append((chat_id, file_path))
        return SimpleNamespace(message_id=345)

    monkeypatch.setattr("services.fast_send_audio.send_audio_cached", send_cached)
    pre = await complete_pre_score_and_send(uid, platform="telegram", score=0, senders=SenderRegistry(), telegram_bot=bot, session_id=session_id)
    assert pre.ok and pre.prompt_done
    assert sends == [(uid, audio)]
    again = await complete_pre_score_and_send(uid, platform="telegram", score=0, senders=SenderRegistry(), telegram_bot=bot, session_id=session_id)
    assert again.ok and sends == [(uid, audio)]
    assert confirm_pending_audio_delivery(uid, platform="telegram", sequence_key="demo") is not None
    post = await complete_post_score_and_send_next(uid, platform="telegram", score=2, senders=SenderRegistry(), telegram_bot=bot, session_id=session_id)
    assert post.ok
    final = get_session(session_id)
    assert final is not None and final.pre_score == 0 and final.post_score == 2 and final.audio_sent == 1
    assert get_wallet(uid).used_tokens == 0


@pytest.mark.asyncio
async def test_failed_enqueue_never_confirms_or_clears_user_selection(monkeypatch):
    monkeypatch.setattr(demo, "exclusive_candidate_enabled", lambda: False)
    monkeypatch.setattr(demo, "replace_demo_schedule", lambda *args, **kwargs: False)
    msg, state = Message(812343, "23:56"), State()
    await demo.msg_demo_time(msg, state)
    assert not state.cleared
    assert "Не удалось подтвердить" in msg.answers[-1]
    assert "Отлично" not in msg.answers[-1]


def test_schedule_replacement_rolls_back_both_rows_on_reminder_conflict():
    from services.jobs import add_job, replace_demo_schedule

    uid = 812344
    old_send = "2026-12-23T09:00:00+00:00"
    old_reminder = "2026-12-23T08:55:00+00:00"
    new_send = "2026-12-23T10:00:00+00:00"
    new_reminder = "2026-12-23T09:55:00+00:00"
    assert replace_demo_schedule(uid, old_send, {"kind": "work"}, reminder_at_utc=old_reminder)
    assert add_job(uid, "demo_reminder", new_reminder, {"kind": "home"})
    with db() as conn:
        conn.execute("UPDATE jobs SET done_at=? WHERE user_id=? AND run_at_utc=?", (new_reminder, uid, new_reminder))
    assert not replace_demo_schedule(uid, new_send, {"kind": "home"}, reminder_at_utc=new_reminder)
    with db() as conn:
        rows = conn.execute("SELECT job_type, run_at_utc FROM jobs WHERE user_id=? AND done_at IS NULL ORDER BY job_type", (uid,)).fetchall()
    assert [(row["job_type"], row["run_at_utc"]) for row in rows] == [("demo_reminder", old_reminder), ("demo_send", old_send)]
    # The previously scheduled reminder must also be retired on immediate cross-demo.
    assert replace_demo_schedule(uid, new_send, {"kind": "home", "src": "cross"})
    with db() as conn:
        rows = conn.execute("SELECT job_type, run_at_utc FROM jobs WHERE user_id=? AND done_at IS NULL", (uid,)).fetchall()
    assert [(row["job_type"], row["run_at_utc"]) for row in rows] == [("demo_send", new_send)]


def test_schedule_replacement_never_cancels_claimed_delivery():
    from services.jobs import claim_due_jobs, replace_demo_schedule

    uid = 812345
    old = "2026-12-23T08:00:00+00:00"
    assert replace_demo_schedule(uid, old, {"kind": "work"})
    claimed = next(job for job in claim_due_jobs(old) if job.user_id == uid)
    assert not replace_demo_schedule(uid, "2026-12-23T09:00:00+00:00", {"kind": "home"})
    with db() as conn:
        row = conn.execute("SELECT run_at_utc, lock_token FROM jobs WHERE user_id=? AND done_at IS NULL", (uid,)).fetchone()
    assert row["run_at_utc"] == old and row["lock_token"] == claimed.lock_token


def test_concurrent_schedule_changes_leave_one_matching_delivery_and_reminder():
    from concurrent.futures import ThreadPoolExecutor
    from services.jobs import replace_demo_schedule

    uid = 812346
    choices = [("2026-12-23T08:00:00+00:00", "2026-12-23T07:55:00+00:00", "work"),
               ("2026-12-23T09:00:00+00:00", "2026-12-23T08:55:00+00:00", "home")]
    def move(choice):
        send, reminder, kind = choice
        return replace_demo_schedule(uid, send, {"kind": kind}, reminder_at_utc=reminder)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(move, choices))
    import json
    with db() as conn:
        rows = conn.execute("SELECT job_type, run_at_utc, payload FROM jobs WHERE user_id=? AND done_at IS NULL", (uid,)).fetchall()
    assert len(rows) == 2
    by_type = {row["job_type"]: row for row in rows}
    send, reminder = by_type["demo_send"], by_type["demo_reminder"]
    assert (send["run_at_utc"], reminder["run_at_utc"], json.loads(send["payload"])["kind"]) in choices
    assert json.loads(send["payload"])["kind"] == json.loads(reminder["payload"])["kind"]


@pytest.mark.asyncio
async def test_user_new_time_with_conflicting_reminder_preserves_previous_schedule(monkeypatch):
    from services.jobs import add_job

    uid = 812347
    zone = ZoneInfo("Europe/Moscow")
    now = datetime(2026, 12, 23, 8, 0, tzinfo=zone)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(demo, "datetime", Clock)
    monkeypatch.setattr(demo, "get_user_timezone", lambda user_id: "Europe/Moscow")
    monkeypatch.setattr(demo, "exclusive_candidate_enabled", lambda: False)
    initial = Message(uid, "10:00")
    await demo.msg_demo_time(initial, State())
    assert "Отлично" in initial.answers[-1]
    conflict = "2026-12-23T07:55:00+00:00"
    assert add_job(uid, "demo_reminder", conflict, {"kind": "work"})
    with db() as conn:
        conn.execute("UPDATE jobs SET done_at=? WHERE user_id=? AND run_at_utc=?", (conflict, uid, conflict))
    changed, state = Message(uid, "11:00"), State()
    await demo.msg_demo_time(changed, state)
    assert not state.cleared
    assert "Прежнее расписание не изменено" in changed.answers[-1]
    with db() as conn:
        rows = conn.execute("SELECT run_at_utc FROM jobs WHERE user_id=? AND done_at IS NULL ORDER BY run_at_utc", (uid,)).fetchall()
    assert [row["run_at_utc"] for row in rows] == ["2026-12-23T06:55:00+00:00", "2026-12-23T07:00:00+00:00"]


@pytest.mark.asyncio
async def test_candidate_schedule_accepts_only_time_within_authorized_lease(monkeypatch):
    from core.candidate_access import CandidateDemoScope
    uid = 812348
    zone = ZoneInfo("Europe/Moscow")
    local = datetime(2026, 12, 22, 23, 55, 10, tzinfo=zone)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return local.astimezone(tz) if tz else local.replace(tzinfo=None)
    monkeypatch.setattr(demo, "datetime", Clock)
    monkeypatch.setattr(demo, "get_user_timezone", lambda user_id: "Europe/Moscow")
    monkeypatch.setattr(demo, "exclusive_candidate_enabled", lambda: True)
    monkeypatch.setattr(demo, "candidate_demo_scope", lambda: CandidateDemoScope(uid, int(local.timestamp())-10, int((local + timedelta(minutes=4)).timestamp())))
    monkeypatch.setattr(demo, "candidate_demo_scheduler_ready", lambda: False)
    disabled, state = Message(uid, "23:56"), State()
    await demo.msg_demo_time(disabled, state)
    assert "отключена" in disabled.answers[-1]
    monkeypatch.setattr(demo, "candidate_demo_scheduler_ready", lambda: True)
    valid, state = Message(uid, "23:56"), State()
    await demo.msg_demo_time(valid, state)
    assert state.cleared and "шкалу состояния" in valid.answers[-1]
    late, state = Message(uid, "00:10"), State()
    await demo.msg_demo_time(late, state)
    assert not state.cleared and "отправка за его пределами не запланирована" in late.answers[-1]
    with db() as conn:
        rows = conn.execute("SELECT user_id,job_type,run_at_utc FROM jobs").fetchall()
    assert len(rows) == 1 and rows[0]["user_id"] == uid and rows[0]["job_type"] == "demo_send"
    assert datetime.fromisoformat(rows[0]["run_at_utc"]) == local.replace(second=0) + timedelta(minutes=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "enabled", "disabled", "wrong-actor", "no-worker", "no-message"])
async def test_demo_kind_selection_respects_scheduler_availability(monkeypatch, mode):
    from unittest.mock import AsyncMock
    from core.candidate_access import CandidateDemoScope
    from handlers.text_input_parts.states import InputState

    uid = 812349
    msg = Message(uid, "")
    state = SimpleNamespace(clear=AsyncMock(), update_data=AsyncMock(), set_state=AsyncMock())
    cb = SimpleNamespace(from_user=SimpleNamespace(id=uid), data="demo_kind_work")
    monkeypatch.setattr(demo, "safe_answer_callback", AsyncMock())
    monkeypatch.setattr(demo, "_callback_message", lambda cb: None if mode == "no-message" else msg)
    monkeypatch.setattr(demo, "exclusive_candidate_enabled", lambda: mode != "normal")
    monkeypatch.setattr(demo, "candidate_demo_scope", lambda: None if mode == "disabled" else CandidateDemoScope(uid + (mode == "wrong-actor"), 1000, 1300))
    monkeypatch.setattr(demo, "candidate_demo_scheduler_ready", lambda: mode != "no-worker")
    await demo.pick_demo_kind(cb, state)
    if mode in {"normal", "enabled", "no-message"}:
        state.update_data.assert_awaited_once_with(demo_kind="work")
        state.set_state.assert_awaited_once_with(InputState.demo_time)
        state.clear.assert_not_awaited()
        if mode != "no-message":
            assert "HH:MM" in msg.answers[-1]
    else:
        state.clear.assert_awaited_once()
        state.set_state.assert_not_awaited()
        assert "отключена" in msg.answers[-1]
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


@pytest.mark.parametrize("actor,window", [(11, None), (None, ("2026-12-22T21:00:00+00:00", "2026-12-22T21:10:00+00:00")), (0, ("2026-12-22T21:00:00+00:00", "2026-12-22T21:10:00+00:00")), (11, ("2026-12-22T21:10:00+00:00", "2026-12-22T21:00:00+00:00"))])
def test_invalid_demo_queue_scope_never_falls_back_to_unrestricted_claim(actor, window):
    from services.jobs import add_job, claim_due_jobs
    now = "2026-12-22T21:00:00+00:00"
    assert add_job(11, "funnel_offer", now)
    with pytest.raises(ValueError):
        claim_due_jobs(now, demo_user_id=actor, demo_window=window)
    with db() as conn:
        assert conn.execute("SELECT locked_at FROM jobs").fetchone()[0] is None


@pytest.mark.asyncio
async def test_failed_telegram_send_reuses_same_session_and_shows_actual_queue_state(monkeypatch, tmp_path):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage
    from services.demo_scheduling import describe_demo_schedule, schedule_demo
    from services.jobs import demo_queue_counts, latest_demo_job_status
    from services.messenger import text_ui_router

    uid = 812349
    zone = ZoneInfo("Europe/Moscow")
    local = datetime(2026, 12, 22, 23, 55, 10, tzinfo=zone)
    clock = local.astimezone(ZoneInfo("UTC"))
    record_channel_identity(uid, "telegram", str(uid))
    monkeypatch.setattr("services.demo_scheduling.get_user_timezone", lambda uid: zone.key)
    monkeypatch.setattr(engine_module, "utc_now", lambda: clock)
    monkeypatch.setattr(engine_module, "utc_now_iso", lambda: clock.isoformat())
    monkeypatch.setenv("ENGINE_TICK_MIN_INTERVAL", "0")
    result = schedule_demo(uid, kind="work", hour=23, minute=56, platform="telegram",
                           timezone_name=zone.key, timezone=zone, now_local=local)
    assert result.ok
    assert "23:56" in describe_demo_schedule(uid, now_utc=clock)[0]
    assert latest_demo_job_status(uid, now_utc=clock.isoformat()).state == "planned"
    audio = tmp_path / "demo.mp3"
    audio.write_bytes(b"synthetic audio")
    monkeypatch.setattr(engine_module, "pick_demo_file", lambda kind: audio)

    class Bot:
        def __init__(self):
            self.messages = []

        async def send_message(self, user_id, text, **kwargs):
            self.messages.append(kwargs["reply_markup"])
            if len(self.messages) == 1:
                raise TelegramNetworkError(method=SendMessage(chat_id=user_id, text=text), message="fixture timeout")

    bot = Bot()
    engine = engine_module.Engine()
    start_db_writer()
    try:
        clock = clock.replace(second=0) + timedelta(minutes=1)
        await engine.tick(bot)
        retry = latest_demo_job_status(uid, now_utc=clock.isoformat())
        assert retry.state == "retry"
        assert retry.scheduled_at_utc != retry.next_attempt_at_utc
        display, route = describe_demo_schedule(uid, now_utc=clock)
        assert route == "work" and "23:56" in display and "23:57" in display
        assert "не подтверждена" in display
        assert demo_queue_counts(now_utc=clock.isoformat(), since_utc=local.date().isoformat())["retrying"] == 1
        # The same account can inspect its plan from its linked native client.
        record_channel_identity(uid, "vk", "2147483998")
        _, replies = text_ui_router.handle_incoming_text(uid, platform="vk", external_user_id="2147483998", text="demo")
        assert "Telegram" in replies[-1].text and "не подтверждена" in replies[-1].text
        clock += timedelta(minutes=1)
        await engine.tick(bot)
        assert len(bot.messages) == 2
        initial = bot.messages[0].inline_keyboard[0][0].callback_data
        retried = bot.messages[1].inline_keyboard[0][0].callback_data
        assert initial == retried
        assert latest_demo_job_status(uid, now_utc=clock.isoformat()).state == "processed"
        assert demo_queue_counts(now_utc=clock.isoformat(), since_utc=local.date().isoformat())["failed"] == 0
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM mood_sessions WHERE user_id=? AND source='demo'", (uid,)).fetchone()[0] == 1
            assert conn.execute("SELECT last_error FROM jobs WHERE user_id=? AND job_type='demo_send'", (uid,)).fetchone()[0] is None
    finally:
        await stop_db_writer()


def test_shared_demo_session_owner_is_atomic_and_keeps_other_route_independent():
    from concurrent.futures import ThreadPoolExecutor
    from services.mood import get_or_create_demo_session, mark_audio_sent

    uid = 812350
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: get_or_create_demo_session(uid, kind="work", day="2026-12-23"), range(24)))
    assert len(set(ids)) == 1
    other = get_or_create_demo_session(uid, kind="home", day="2026-12-23")
    assert other != ids[0]
    mark_audio_sent(ids[0])
    assert get_or_create_demo_session(uid, kind="work", day="2026-12-23") != ids[0]


@pytest.mark.asyncio
async def test_missing_audio_is_terminal_and_visible_to_listener_and_admin(monkeypatch):
    from services.demo_scheduling import describe_demo_schedule
    from services.jobs import demo_queue_counts, latest_demo_job_status, replace_demo_schedule

    uid = 812352
    now = datetime.now(ZoneInfo("UTC")).replace(microsecond=0)
    record_channel_identity(uid, "telegram", str(uid))
    monkeypatch.setattr(engine_module, "utc_now", lambda: now)
    monkeypatch.setattr(engine_module, "utc_now_iso", lambda: now.isoformat())
    monkeypatch.setattr(engine_module, "pick_demo_file", lambda kind: None)
    monkeypatch.setenv("ENGINE_TICK_MIN_INTERVAL", "0")
    assert replace_demo_schedule(uid, now.isoformat(), {"kind": "work"})
    assert latest_demo_job_status(uid, now_utc=now.isoformat()).state == "due"
    messages = []

    class Bot:
        async def send_message(self, user_id, text, **kwargs):
            messages.append((user_id, text))

    engine = engine_module.Engine()
    start_db_writer()
    try:
        await engine.tick(Bot())
        await engine.tick(Bot())
        assert len(messages) == 1 and "аудиофайл не найден" in messages[0][1]
    finally:
        await stop_db_writer()
    assert latest_demo_job_status(uid, now_utc=now.isoformat()).state == "failed"
    status, route = describe_demo_schedule(uid, now_utc=now)
    assert "Не удалось выполнить" in status and route == "work"
    counts = demo_queue_counts(now_utc=now.isoformat(), since_utc=(now-timedelta(days=1)).isoformat())
    assert counts == {"planned": 0, "due": 0, "retrying": 0, "failed": 1, "processed": 0}
    assert replace_demo_schedule(uid, (now+timedelta(minutes=1)).isoformat(), {"kind": "home"})
    assert "Вечер" in describe_demo_schedule(uid, now_utc=now)[0]


def test_demo_queue_status_tracks_lock_and_legacy_success_without_false_failure(monkeypatch):
    from services.demo_scheduling import describe_demo_schedule
    from services.jobs import claim_due_jobs, demo_queue_counts, latest_demo_job_status, mark_done, replace_demo_schedule

    uid = 812353
    now = datetime.now(ZoneInfo("UTC")).replace(microsecond=0)
    assert latest_demo_job_status(uid, now_utc=now.isoformat()) is None
    assert describe_demo_schedule(uid, now_utc=now) == ("", None)
    assert replace_demo_schedule(uid, now.isoformat(), {"kind": "work", "platform": "max"})
    job = claim_due_jobs(now.isoformat())[0]
    assert latest_demo_job_status(uid, now_utc=now.isoformat()).state == "processing"
    assert "Доставка ещё не подтверждена" in describe_demo_schedule(uid, now_utc=now)[0]
    assert mark_done(job.id, job.lock_token)
    # Older runtime kept last_error after a successful retry; exact idempotency
    # marker proves the job completed even if that historical column is stale.
    with db() as conn:
        conn.execute("UPDATE jobs SET last_error=? WHERE id=?", ("historical transient error", job.id))
    assert latest_demo_job_status(uid, now_utc=now.isoformat()).state == "processed"
    assert "Запрос обработан" in describe_demo_schedule(uid, now_utc=now)[0]
    assert demo_queue_counts(now_utc=now.isoformat(), since_utc=(now-timedelta(days=1)).isoformat())["processed"] == 1
    with db() as conn:
        conn.execute("UPDATE jobs SET payload=? WHERE id=?", ("{}", job.id))
    assert latest_demo_job_status(uid, now_utc=now.isoformat()) is None
    # Damaged historical queue rows cannot crash the listener menu or
    # invent a time/provider. Exercise actual persisted SQLite metadata.
    for payload in ("not-json", "[]", '{"kind":[]}', '{"kind":"work","platform":{}}'):
        with db() as conn:
            conn.execute("UPDATE jobs SET payload=? WHERE id=?", (payload, job.id))
        assert latest_demo_job_status(uid, now_utc=now.isoformat()) is None
    with db() as conn:
        conn.execute("UPDATE jobs SET payload=?,job_key=? WHERE id=?",
                     ('{"kind":"work"}', f"j:demo_send:{uid}:999999999999999999999:invalid", job.id))
    assert latest_demo_job_status(uid, now_utc=now.isoformat()) is None
    with db() as conn:
        conn.execute("UPDATE jobs SET run_at_utc=? WHERE id=?", ("bad-date", job.id))
    assert latest_demo_job_status(uid, now_utc=now.isoformat()) is None
    monkeypatch.setattr("services.demo_scheduling.latest_demo_job_status", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("fixture")))
    assert "Не удалось проверить расписание" in describe_demo_schedule(uid, now_utc=now)[0]


@pytest.mark.asyncio
async def test_admin_demo_report_shows_real_queue_without_claiming_listening(monkeypatch):
    from types import SimpleNamespace
    from handlers.admin_reports import demo_brief
    from services.jobs import claim_due_jobs, mark_done, replace_demo_schedule

    now = datetime.now(ZoneInfo("UTC")).replace(microsecond=0)
    assert replace_demo_schedule(812360, now.isoformat(), {"kind": "work", "platform": "vk"})
    job = claim_due_jobs(now.isoformat())[0]
    assert mark_done(job.id, job.lock_token, last_error="fixture provider failure")
    assert replace_demo_schedule(812361, (now+timedelta(minutes=10)).isoformat(), {"kind": "home", "platform": "max"})
    edits = []

    async def edit(cb, text, **kwargs):
        edits.append((text, kwargs))

    monkeypatch.setattr(demo_brief, "safe_edit", edit)
    assert await demo_brief.run(SimpleNamespace(), None, SimpleNamespace(staff_kb="existing"), None)
    text, kwargs = edits[0]
    assert "запланированы: 1" in text and "завершено с ошибкой: 1" in text
    assert "Обработка не означает прослушивание" in text
    assert kwargs["reply_markup"] == "existing"


@pytest.mark.asyncio
async def test_already_delivered_demo_has_no_replay_offer_or_redundant_reminder(monkeypatch):
    from services.demo_analytics import record_demo_sent
    from services.demo_scheduling import describe_demo_schedule
    from services.jobs import replace_demo_schedule

    uid = 812364
    now = datetime.now(ZoneInfo("UTC")).replace(microsecond=0)
    assert replace_demo_schedule(uid, (now+timedelta(minutes=5)).isoformat(),
                                 {"kind": "work"}, reminder_at_utc=now.isoformat())
    record_demo_sent(uid, "work", 123, now.isoformat(), 60)
    status, route = describe_demo_schedule(uid, now_utc=now)
    assert "уже отправлялось" in status and route is None
    class Bot:
        async def send_message(self, *_args, **_kwargs):
            raise AssertionError("already received practice cannot issue another reminder")
    await engine_module.Engine()._demo_reminder(Bot(), uid, {"kind": "work"})
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='demo_reminder_skipped'", (uid,)).fetchone()[0] == 1
    monkeypatch.setattr("services.demo_scheduling.demo_sent_kinds", lambda *_args: (_ for _ in ()).throw(RuntimeError("fixture")))
    status, route = describe_demo_schedule(uid, now_utc=now)
    assert "Не удалось подтвердить" in status and route is None
