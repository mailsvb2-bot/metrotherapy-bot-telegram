from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from core import engine as engine_module
from runtime.messenger_senders import _next_vk_random_id
from services import demo_scheduling, mood_text_flow_core
from services.db import db
from services.db_writer import start_db_writer, stop_db_writer
from services.messenger import reply_dispatcher, text_ui_router
from services.messenger.preferences import record_channel_identity
from services.mood import get_session
from services.pending import clear_pending
from services.practice_tokens import get_wallet

pytestmark = pytest.mark.usefixtures("isolated_job_db")


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "kind"), [("vk", "work"), ("max", "home")])
async def test_native_scheduled_demo_full_path_retry_and_matching_recipient(monkeypatch, tmp_path: Path, platform: str, kind: str):
    zone = ZoneInfo("Europe/Moscow")
    local = datetime(2026, 12, 22, 23, 50, tzinfo=zone)
    progress_time = local

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return progress_time.astimezone(tz) if tz else progress_time.replace(tzinfo=None)

    monkeypatch.setattr(demo_scheduling, "datetime", Clock)
    monkeypatch.setattr(demo_scheduling, "get_user_timezone", lambda uid: zone.key)
    monkeypatch.setattr(demo_scheduling, "exclusive_candidate_enabled", lambda: False)
    monkeypatch.setattr(engine_module, "utc_now", lambda: progress_time.astimezone(ZoneInfo("UTC")))
    monkeypatch.setattr(engine_module, "utc_now_iso", lambda: progress_time.astimezone(ZoneInfo("UTC")).isoformat())
    monkeypatch.setenv("ENGINE_TICK_MIN_INTERVAL", "0")

    audio = tmp_path / "demo.ogg"
    audio.write_bytes(b"synthetic test audio")
    monkeypatch.setattr(engine_module, "pick_demo_file", lambda selected: audio if selected == kind else None)
    monkeypatch.setattr(mood_text_flow_core, "pick_demo_file", lambda selected: audio if selected == kind else None)
    monkeypatch.setattr(mood_text_flow_core, "ensure_vk_opus_file", lambda path: path)
    monkeypatch.setattr(mood_text_flow_core, "ensure_max_opus_file", lambda path: path)

    external = "2147483999"
    uid, _ = text_ui_router.handle_incoming_text(812700, platform=platform, external_user_id=external, text="demo")
    def incoming(text):
        user, replies = text_ui_router.handle_incoming_text(812700, platform=platform, external_user_id=external, text=text)
        assert user == uid
        return replies

    try:
        assert "HH:MM" in incoming("demo_schedule_" + kind)[0].text
        assert "формате HH:MM" in incoming("25:80")[0].text
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        # A time on another linked messenger must not consume this choice.
        record_channel_identity(uid, "telegram", "812701")
        text_ui_router.handle_incoming_text(812701, platform="telegram", external_user_id="812701", text="23:56")
        assert "23:56" in incoming("23:56")[0].text
        # Last touch elsewhere must not redirect the selected delivery.
        record_channel_identity(uid, "telegram", "812701")
        with db() as conn:
            queued = conn.execute("SELECT job_type, payload FROM jobs WHERE user_id=? ORDER BY run_at_utc", (uid,)).fetchall()
        assert [(row["job_type"], json.loads(row["payload"])) for row in queued] == [
            ("demo_reminder", {"kind": kind, "platform": platform}),
            ("demo_send", {"kind": kind, "platform": platform}),
        ]

        messages, audios = [], []
        missing_receipt = True
        class Sender:
            async def send_text(self, external_user_id, text, **kwargs):
                nonlocal missing_receipt
                assert external_user_id == external
                key = _next_vk_random_id() if platform == "vk" else None
                messages.append((text, kwargs, key))
                if "Перед" in text and missing_receipt:
                    missing_receipt = False
                    return {}
                return 16 if platform == "vk" else {"body": {"mid": "m.synthetic"}}

            async def send_audio_file(self, external_user_id, path, **kwargs):
                assert external_user_id == external
                audios.append(path)
                return {"message_id": "test-audio"}

        sender = Sender()
        monkeypatch.setattr(reply_dispatcher, "VkBotSender", lambda: sender)
        monkeypatch.setattr(reply_dispatcher, "MaxBotSender", lambda: sender)
        class NoTelegram:
            async def send_message(self, *_args, **_kwargs):
                raise AssertionError("Native job must not be sent to Telegram")

        bot, engine = NoTelegram(), engine_module.Engine()
        start_db_writer()
        try:
            await engine.tick(bot)
            assert not messages
            progress_time = local + timedelta(minutes=1)
            await engine.tick(bot)
            assert len(messages) == 1 and "Напоминание" in messages[0][0]
            progress_time = local + timedelta(minutes=6)
            await engine.tick(bot)
            assert len(messages) == 2 and "Перед" in messages[-1][0]
            with db() as conn:
                job = conn.execute("SELECT retries, done_at FROM jobs WHERE user_id=? AND job_type='demo_send'", (uid,)).fetchone()
                sid = conn.execute("SELECT id FROM mood_sessions WHERE user_id=? AND source='demo'", (uid,)).fetchone()[0]
            assert job["retries"] == 1 and job["done_at"] is None
            progress_time += timedelta(minutes=1)
            await engine.tick(bot)
            assert len(messages) == 3 and "Перед" in messages[-1][0]
            if platform == "vk":
                assert messages[-2][2] == messages[-1][2]
            with db() as conn:
                job = conn.execute("SELECT done_at FROM jobs WHERE user_id=? AND job_type='demo_send'", (uid,)).fetchone()
                sessions = conn.execute("SELECT id FROM mood_sessions WHERE user_id=? AND source='demo'", (uid,)).fetchall()
            assert job["done_at"] is not None
            assert [row[0] for row in sessions] == [sid]
            with db() as conn:
                prompts = conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='demo_pre_prompt_sent'", (uid,)).fetchone()[0]
            assert prompts == 1
            await engine.tick(bot)
            assert len(messages) == 3
        finally:
            await stop_db_writer()

        for action in (f"mood:pre:{sid}:0", "done", f"mood:post:{sid}:2"):
            await reply_dispatcher.send_reply_bundle(platform, external, uid, incoming(action))
        assert audios == [audio]
        completed = get_session(sid)
        assert completed is not None
        assert (completed.pre_score, completed.post_score, completed.audio_sent) == (0, 2, 1)
        assert get_wallet(uid).used_tokens == 0
        # The existing admin report exposes the same scheduled and accepted
        # prompt facts, never confusing a failed transport attempt with a send.
        from handlers.admin_reports import demo_brief
        reports = []
        async def edit(_cb, text, **_kwargs):
            reports.append(text)
        monkeypatch.setattr(demo_brief, "safe_edit", edit)
        assert await demo_brief.run(None, None, SimpleNamespace(staff_kb=None), None)
        assert "выбрали время (уник.): 1" in reports[0]
        assert "получили шкалу ДО по расписанию (уник.): 1" in reports[0]
    finally:
        clear_pending(uid)


def test_native_schedule_is_not_accepted_without_authorized_candidate_window(monkeypatch):
    monkeypatch.setattr(demo_scheduling, "exclusive_candidate_enabled", lambda: True)
    monkeypatch.setattr(demo_scheduling, "candidate_demo_scope", lambda: None)
    uid, replies = text_ui_router.handle_incoming_text(812755, platform="vk", external_user_id="812755", text="demo_schedule_work")
    assert "отключена" in replies[0].text
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=?", (uid,)).fetchone()[0] == 0


def test_demo_schedule_dst_gap_and_repeat_hour_choose_real_future_instant():
    zone = ZoneInfo("Europe/Amsterdam")
    times = []
    def enqueue(_uid, when, payload, **kw):
        times.append((datetime.fromisoformat(when), payload))
        return True
    args = dict(user_id=1, kind="work", hour=2, minute=30, platform="vk", timezone_name=zone.key,
                timezone=zone, enqueue=enqueue, record=lambda *_a: None)
    # Spring-forward time 02:30 does not occur today; explicitly confirm tomorrow.
    result = demo_scheduling.schedule_demo(**args, now_local=datetime(2026, 3, 29, 1, 0, tzinfo=zone))
    assert result.ok and "Завтра" in result.text
    assert times[-1][0].astimezone(zone).isoformat() == "2026-03-30T02:30:00+02:00"
    # First occurrence elapsed, second occurrence still in the future.
    result = demo_scheduling.schedule_demo(**args, now_local=datetime(2026, 10, 25, 2, 45, tzinfo=zone, fold=0))
    assert result.ok and "Сегодня" in result.text
    assert times[-1][0].astimezone(zone).fold == 1
