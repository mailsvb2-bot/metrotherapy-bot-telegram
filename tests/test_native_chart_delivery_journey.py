"""One real mood history and real native PNG across all three messenger owners.

Only provider HTTP/Telegram transport is mocked. The hermetic test DB, account
identity linking, callback/router, period query, native process and upload
assembly are real.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram.types import CallbackQuery, Chat, Message, User

from config.settings import settings
from handlers import post_chart
from runtime.messenger_senders import MaxBotSender, VkBotSender
from services.accounts.identity import link_channel_to_account
from services.chart_renderer import validate_png
from services.messenger import progress_charts, reply_dispatcher
from services.messenger.text_ui_router import handle_incoming_text
from services.mood import create_session, set_post, set_pre


def _session(user_id: int, day: str, score: int) -> int:
    session = create_session(user_id, kind="work", source="manual", day=day)
    assert set_pre(session, score)
    assert set_post(session, score + 1)
    return session


def test_native_chart_period_query_and_linked_messenger_deliveries(monkeypatch, tmp_path: Path):
    account = 123456789
    recipients = {"telegram": str(account), "vk": "238191212", "max": "928012345"}
    for channel, recipient in recipients.items():
        assert link_channel_to_account(account, channel, recipient, verified=True, link_source="hermetic_test") == account
    other = 123456790
    link_channel_to_account(other, "telegram", str(other), verified=True, link_source="hermetic_test")
    today = datetime.now(ZoneInfo(str(settings.TIMEZONE or "Europe/Moscow"))).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    first = _session(account, yesterday, -4)
    for i in range(81):
        latest = _session(account, today.isoformat(), i % 8 - 7)
    foreign = _session(other, yesterday, 7)
    monkeypatch.setattr(progress_charts, "DATA_DIR", tmp_path)

    # Real SQLite rows: 81 newer ratings used to hide all of yesterday.
    old_path = progress_charts.build_vk_mood_progress_chart_path(account, period="yesterday")
    assert old_path is not None
    assert f"_yesterday_{first}_1_" in old_path.name
    old_png = old_path.read_bytes()
    validate_png(old_png, 1400, 770)
    all_path = progress_charts.build_vk_mood_progress_chart_path(account)
    assert all_path is not None
    assert f"_all_{latest}_80_" in all_path.name
    all_png = all_path.read_bytes()
    assert old_png != all_png
    validate_png(all_png, 1400, 770)

    uploaded: dict[str, list[bytes]] = {"vk": [], "max": []}
    delivered: dict[str, list[str]] = {"vk": [], "max": []}
    async def vk_method(self, method, params):
        if method == "photos.getMessagesUploadServer":
            return {"response": {"upload_url": "https://upload.example/photo"}}
        if method == "photos.saveMessagesPhoto":
            return {"response": [{"owner_id": 1, "id": 2, "access_key": "test-key"}]}
        if method == "messages.send":
            if params.get("attachment"):
                assert params["attachment"] == "photo1_2_test-key"
                assert str(params.get("peer_id") or params.get("user_id")) == recipients["vk"]
                delivered["vk"].append(params["attachment"])
            return {"response": 99}
        raise AssertionError(f"unexpected VK method: {method}")

    def vk_upload(url, *, field_name, path):
        assert url == "https://upload.example/photo" and field_name == "photo"
        uploaded["vk"].append(Path(path).read_bytes())
        return {"server": 123, "photo": "[{}]", "hash": "test"}

    def max_request(url, *, method, headers, payload, **kwargs):
        assert method == "POST"
        if "/uploads?type=image" in url:
            return {"url": "https://upload.example/max"}
        assert "/messages?user_id=" + recipients["max"] in url
        for attachment in (payload or {}).get("attachments", []):
            if attachment.get("type") == "image":
                assert attachment["payload"]["token"] == "test-image-token"
                delivered["max"].append("test-image-token")
        return {"message": {"body": {"mid": "test-message"}}}

    def max_upload(url, *, field_name, path, **kwargs):
        assert url == "https://upload.example/max" and field_name == "data"
        uploaded["max"].append(Path(path).read_bytes())
        return {"photos": {"photo": {"token": "test-image-token"}}}

    monkeypatch.setattr(VkBotSender, "_vk_method", vk_method)
    monkeypatch.setattr("runtime.messenger_vk_sender.multipart_upload", vk_upload)
    monkeypatch.setattr("runtime.messenger_max_sender.json_request", max_request)
    monkeypatch.setattr("runtime.messenger_max_sender.multipart_upload", max_upload)
    monkeypatch.setattr(reply_dispatcher, "VkBotSender", lambda: VkBotSender(token="test-token"))
    monkeypatch.setattr(reply_dispatcher, "MaxBotSender", lambda: MaxBotSender(token="test-token"))

    async def dispatch():
        for channel in ("vk", "max"):
            canonical, replies = handle_incoming_text(int(recipients[channel]), platform=channel,
                external_user_id=recipients[channel], text="state:yesterday")
            assert canonical == account
            assert any(r.kind == "progress_chart" and r.meta["period"] == "yesterday" for r in replies)
            await reply_dispatcher.send_reply_bundle(channel, recipients[channel], canonical, replies)
        assert uploaded == {"vk": [old_png], "max": [old_png]}
        assert all(delivered.values())

    asyncio.run(dispatch())

    photos, notices = [], []
    async def answer_photo(self, photo, **kwargs):
        photos.append(photo.data)
    async def answer(self, text, **kwargs):
        notices.append(text)
    async def answer_callback(*args, **kwargs):
        return None

    monkeypatch.setattr(Message, "answer_photo", answer_photo)
    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(post_chart, "safe_answer_callback", answer_callback)

    def callback(session_id):
        return CallbackQuery(id="test", from_user=User(id=account, is_bot=False, first_name="Тест"),
            chat_instance="test", data=f"post:chart:{session_id}",
            message=Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=account, type="private")))

    asyncio.run(post_chart.post_score_chart(callback(latest)))
    assert photos == [all_png]
    asyncio.run(post_chart.post_score_chart(callback(foreign)))
    assert photos == [all_png]
    assert len(notices) == 1 and "вашу сессию" in notices[0]


def test_new_linked_messenger_rating_never_deletes_chart_during_existing_upload(monkeypatch, tmp_path):
    account = 123456781
    recipients = {"vk": "238191211", "max": "928012344"}
    for channel, recipient in recipients.items():
        assert link_channel_to_account(account, channel, recipient, verified=True, link_source="hermetic_test") == account
    today = datetime.now(ZoneInfo(str(settings.TIMEZONE or "Europe/Moscow"))).date().isoformat()
    first = _session(account, today, -4)
    monkeypatch.setattr(progress_charts, "DATA_DIR", tmp_path)
    uploaded = {}
    paths = []
    notices = []
    waiting = asyncio.Event()
    updated = asyncio.Event()

    class Sender:
        def __init__(self, channel):
            self.channel = channel

        async def send_image_file(self, external_user_id, path, **kwargs):
            assert external_user_id == recipients[self.channel]
            if self.channel == "vk":
                waiting.set()
                await updated.wait()
            paths.append(Path(path))
            payload = Path(path).read_bytes()
            validate_png(payload, 1400, 770)
            uploaded[self.channel] = payload

        async def send_text(self, external_user_id, text, **kwargs):
            notices.append((self.channel, text))

    async def request(channel):
        await reply_dispatcher._send_progress_chart_or_notice(platform=channel, sender=Sender(channel),
            external_user_id=recipients[channel], canonical_user_id=account)

    async def update_then_request():
        await asyncio.wait_for(waiting.wait(), timeout=10)
        try:
            assert set_post(first, 5)
            await request("max")
        finally:
            updated.set()

    async def scenario():
        await asyncio.gather(request("vk"), update_then_request())

    asyncio.run(scenario())
    assert set(uploaded) == {"vk", "max"}
    assert uploaded["vk"] != uploaded["max"]
    assert not notices
    assert all(not path.exists() for path in paths)


def test_render_failure_is_not_reported_as_missing_rating_data(monkeypatch, tmp_path):
    from services.chart_renderer import ChartRenderError

    user = 123456782
    assert link_channel_to_account(user, "vk", "238191210", verified=True, link_source="hermetic_test") == user
    _session(user, datetime.now(ZoneInfo(str(settings.TIMEZONE or "Europe/Moscow"))).date().isoformat(), -2)
    monkeypatch.setattr(progress_charts, "DATA_DIR", tmp_path)
    def unavailable(_chart):
        raise ChartRenderError("chart_renderer_busy")
    monkeypatch.setattr(progress_charts, "render_chart", unavailable)

    messages = []
    class Sender:
        async def send_image_file(self, *_args, **_kwargs):
            raise AssertionError("renderer failure must not attempt upload")
        async def send_text(self, _user_id, text, **_kwargs):
            messages.append(text)

    asyncio.run(reply_dispatcher._send_progress_chart_or_notice(platform="vk", sender=Sender(),
                external_user_id="238191210", canonical_user_id=user))
    assert len(messages) == 1
    assert "Временно не удалось построить график" in messages[0] and "недостаточно данных" not in messages[0]
