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
    monkeypatch.setattr(demo, "add_job", lambda *args: False)
    msg, state = Message(812343, "23:56"), State()
    await demo.msg_demo_time(msg, state)
    assert not state.cleared
    assert "Не удалось подтвердить" in msg.answers[-1]
    assert "Отлично" not in msg.answers[-1]
