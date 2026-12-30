"""Cross-messenger tariff and demo telemetry through the existing first-party outbox.

Real user route, identity, demo confirmation, database and provider send adapters;
provider network requests mocked. No payment or ad spend.
"""
from __future__ import annotations

import asyncio
import pytest
from pathlib import Path

from runtime.messenger_senders import MaxBotSender, VkBotSender
from services.accounts.identity import link_channel_to_account
from services.db import db
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.growth_conversion_hub import conversion_hub_snapshot
from services.messenger import reply_dispatcher
from services.messenger.audio_progress import AudioProgressItem, confirm_pending_audio_delivery, mark_pending_audio_delivery
from services.messenger.text_ui_router import handle_incoming_text


def test_cross_messenger_conversion_after_actual_tariff_delivery_and_demo_confirmation(monkeypatch):
    account = 89217701
    recipients = {"vk": "89217702", "max":"89217703"}
    for channel, recipient in recipients.items():
        assert link_channel_to_account(account, channel, recipient, verified=True, link_source="hermetic_test") == account
    async def vk_method(self, method, params):
        assert method == "messages.send"
        assert str(params.get("peer_id") or params.get("user_id")) == recipients["vk"]
        return {"response": 99}
    def max_request(url, *, method, headers, payload, **kwargs):
        assert method == "POST" and "/messages?user_id=" + recipients["max"] in url
        return {"message": {"body": {"mid": "test-message"}}}
    monkeypatch.setattr(VkBotSender, "_vk_method", vk_method)
    monkeypatch.setattr("runtime.messenger_max_sender.json_request", max_request)
    monkeypatch.setattr(reply_dispatcher, "VkBotSender", lambda: VkBotSender(token="test-token"))
    monkeypatch.setattr(reply_dispatcher, "MaxBotSender", lambda: MaxBotSender(token="test-token"))
    async def run():
        for channel, recipient in recipients.items():
            canonical, replies = handle_incoming_text(int(recipient), platform=channel, external_user_id=recipient, text="pay")
            assert canonical == account
            assert replies[0].meta["commercial_surface"] == "package_checkout"
            await reply_dispatcher.send_reply_bundle(channel, recipient, canonical, replies)
            item = AudioProgressItem(ordinal=1, anchor=17, title="Private demo title", path=Path("audio/demo/test.opus"))
            mark_pending_audio_delivery(account, item=item, platform=channel, token=None, sequence_key="demo")
            assert confirm_pending_audio_delivery(account, platform=channel, sequence_key="demo") is not None
            assert confirm_pending_audio_delivery(account, platform=channel, sequence_key="demo") is None
    asyncio.run(run())
    run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT conversion_type, source_platform, payload_json, dispatch_allowed FROM growth_conversion_outbox WHERE user_id=? ORDER BY id", (account,)
        )]
    assert [(r["source_platform"],r["conversion_type"]) for r in rows] == [
        ("vk","tariff_open"),("vk","demo_ack"),("max","tariff_open"),("max","demo_ack")
    ]
    assert all(r["dispatch_allowed"] == 0 and "Private demo title" not in r["payload_json"] for r in rows)
    snapshot = conversion_hub_snapshot("today")
    for channel in recipients:
        assert snapshot["messenger_counts"][channel]["demo_ack"] >= 1
        assert snapshot["messenger_counts"][channel]["tariff_open"] >= 1



def test_tariff_telemetry_never_counts_failed_transport_or_retries_success(monkeypatch):
    from runtime.messenger_senders import MessengerTransportError
    account, recipient = 89217711, "89217712"
    assert link_channel_to_account(account, "vk", recipient, verified=True, link_source="hermetic_test") == account
    canonical, replies = handle_incoming_text(int(recipient), platform="vk", external_user_id=recipient, text="pay")
    assert canonical == account
    calls = []
    async def transport_fail(self, method, params):
        calls.append(method)
        raise MessengerTransportError("test rejection")
    monkeypatch.setattr(VkBotSender, "_vk_method", transport_fail)
    monkeypatch.setattr(reply_dispatcher, "VkBotSender", lambda: VkBotSender(token="test-token"))
    with pytest.raises(MessengerTransportError):
        asyncio.run(reply_dispatcher.send_reply_bundle("vk", recipient, canonical, replies))
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM events WHERE user_id=? AND name='sub_menu_open'", (account,)).fetchone()["n"] == 0
    async def transport_ambiguous(self, method, params):
        calls.append(method)
        return {}
    monkeypatch.setattr(VkBotSender, "_vk_method", transport_ambiguous)
    asyncio.run(reply_dispatcher.send_reply_bundle("vk", recipient, canonical, replies))
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM events WHERE user_id=? AND name='sub_menu_open'", (account,)).fetchone()["n"] == 0
    async def transport_ok(self, method, params):
        calls.append(method)
        return {"response": 99}
    def telemetry_fail(*args, **kwargs):
        raise OSError("isolated telemetry outage")
    monkeypatch.setattr(VkBotSender, "_vk_method", transport_ok)
    monkeypatch.setattr(reply_dispatcher, "log_runtime_event", telemetry_fail)
    before = len(calls)
    asyncio.run(reply_dispatcher.send_reply_bundle("vk", recipient, canonical, replies))
    assert len(calls) == before + 1



@pytest.mark.parametrize(("platform","receipt","expected"), [
    ("vk", 12, True), ("vk", True, False), ("vk", 0, False), ("vk", {}, False),
    ("max", {"body":{"mid":"m.123"}}, True), ("max", {"body":{}}, False),
    ("max", {"body":{"mid":" "}}, False), ("max", {"body":{"mid":12}}, False), ("max", None, False),
])
def test_tariff_receipt_requires_concrete_provider_message_id(platform,receipt,expected):
    assert reply_dispatcher._confirmed_text_receipt(platform,receipt) is expected


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_real_demo_confirmation_advances_operational_lead_without_measurement(channel):
    from services import sales_desk
    from services.events import log_runtime_event

    uid = 89217751
    item = AudioProgressItem(ordinal=1, anchor=17, title="Private demo", path=Path("audio/demo/test.opus"))
    log_runtime_event(uid, event_type="audio_listened", source=channel,
                      payload={"sequence_key": "full_series", "source": "manual_confirmed"})
    # Paid listening and a technician's event label cannot create an operational
    # demo lead, unlike the actual demo confirmation facade.
    log_runtime_event(uid, event_type="audio_listened", source=channel,
                      payload={"sequence_key": "demo", "source": "scheduled"})
    sales_desk.sync_sales_leads()
    with db() as conn:
        assert not conn.execute("SELECT id FROM sales_leads WHERE user_id=?", (uid,)).fetchone()
    mark_pending_audio_delivery(uid, item=item, platform=channel, token=None, sequence_key="demo")
    assert confirm_pending_audio_delivery(uid, platform=channel, sequence_key="demo") is not None
    sales_desk.sync_sales_leads()
    with db() as conn:
        lead_id = conn.execute("SELECT id FROM sales_leads WHERE user_id=?", (uid,)).fetchone()[0]
    lead = sales_desk.get_lead(lead_id)
    assert lead["stage"] == "contacted"
    assert lead["source"] == "unknown"
    assert not lead["campaign"]
