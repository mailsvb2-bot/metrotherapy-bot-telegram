from datetime import datetime, timedelta, timezone

import pytest

from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.growth_autopilot import build_growth_autopilot_snapshot, _verified_acquisition_snapshot
from services.growth_conversion_runtime_report import build_local_conversion_export
from services.roles import grant_role


def _entry(*, link, channel, user, choice_at, start_after=None):
    token = growth.issue_measurement_ticket(link["payload"], platform=channel)
    assert token
    if start_after is not None:
        assert growth.redeem_measurement_ticket(user, platform=channel, token=token)
    with db() as conn:
        receipt = conn.execute("SELECT correlation_id FROM events WHERE name='messenger_choice' ORDER BY id DESC LIMIT 1").fetchone()[0]
        conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND correlation_id=?",
                     (choice_at.isoformat(), receipt))
        if start_after is not None:
            conn.execute("UPDATE events SET created_at=? WHERE name='funnel_start_command' AND correlation_id=?",
                         ((choice_at+start_after).isoformat(), receipt))
    return receipt, token


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_autopilot_uses_exact_link_and_24h_not_late_outcome(channel):
    grant_role(88192221, "marketing")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now-timedelta(days=5)
    first = create_ad_link("yandex_direct", campaign="same", creative="same")
    second = create_ad_link("yandex_direct", campaign="same", creative="same")
    late = _entry(link=first, channel=channel, user=88192222, choice_at=old, start_after=timedelta(hours=25))
    _entry(link=second, channel=channel, user=88192223, choice_at=old)
    _entry(link=second, channel=channel, user=88192224, choice_at=old, start_after=timedelta(hours=1))
    snapshot = build_growth_autopilot_snapshot("all")["verified_acquisition"]
    assert snapshot["complete"] and snapshot["horizon_hours"] == 24
    by_id = {row["registered_link_id"]: row for row in snapshot["items"]}
    assert len(by_id) == 2
    a, b = by_id[first["payload"][3:]], by_id[second["payload"][3:]]
    assert (a["choices"], a["starts"], a["mature_choices"], a["mature_starts"]) == (1,1,1,0)
    assert (b["choices"], b["starts"], b["mature_choices"], b["mature_starts"]) == (2,1,2,1)
    csv_bytes = build_local_conversion_export("all", staff_id=88192221, horizon_hours=24)
    assert b"registered_link_id" in csv_bytes
    assert all(private.encode() not in csv_bytes for private in late)


def test_no_start_stale_registration_blocks_chooser_report():
    link = create_ad_link("yandex_direct", campaign="stale", creative="one")
    _entry(link=link, channel="vk", user=88192222, choice_at=datetime.now(timezone.utc)-timedelta(days=5))
    assert _verified_acquisition_snapshot("all", horizon_hours=24)["complete"]
    with db() as conn:
        conn.execute("UPDATE admin_ad_links SET creative='replaced' WHERE id=?", (int(link["payload"][3:]),))
    snapshot = _verified_acquisition_snapshot("all", horizon_hours=24)
    assert not snapshot["complete"]


def test_raw_creative_events_never_labeled_as_canonical_purchase():
    from services.growth_creative_diagnostics import build_creative_diagnostics, format_creative_diagnostics

    labels = {"source":"yandex_direct", "campaign":"same", "creative":"same"}
    raw = build_creative_diagnostics(ad_links={}, event_rows=[{"name":"payment_success","meta":labels}])
    text = "\n".join(format_creative_diagnostics(raw))
    assert "выборка сырых событий" in text and "не подтверждённые покупки" in text
    assert "события оплаты 1" in text


@pytest.mark.asyncio
async def test_native_autopilot_same_fixed_chooser_window_all_three_channels(monkeypatch):
    from unittest.mock import AsyncMock
    from aiogram.types import Message, Chat, User
    from services.messenger import admin_growth_budget
    from handlers.admin import ad_funding_cmd
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    from services.messenger.entrypoints import register_user_entry
    from services.messenger.bridge import issue_bridge_token
    from services.roles import ROLE_ADMIN

    def no_provider_calls(*args, **kwargs):
        raise AssertionError("Owner report must not contact a provider")

    monkeypatch.setattr("requests.get", no_provider_calls)
    monkeypatch.setattr("requests.post", no_provider_calls)
    actor = 88192330
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr("services.growth_autopilot._utc_now", lambda: now)
    first = create_ad_link("yandex_direct", campaign="same", creative="same")
    second = create_ad_link("yandex_direct", campaign="same", creative="same")
    _entry(link=first, channel="vk", user=actor+1, choice_at=now-timedelta(days=5), start_after=timedelta(hours=25))
    _entry(link=second, channel="vk", user=actor+2, choice_at=now-timedelta(days=5), start_after=timedelta(hours=1))
    register_user_entry(actor, platform="telegram", external_user_id=str(actor))
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, GROWTH_AD_BUDGET_PERMISSION, True)
    mount = AsyncMock()
    monkeypatch.setattr(Message, "answer", mount)
    text = "/adfunding autopilot month"
    message = Message(message_id=7, date=now, chat=Chat(id=actor, type="private"),
                      from_user=User(id=actor, is_bot=False, first_name="fixture"), text=text)
    await ad_funding_cmd(message)
    def check(report):
        assert f"ссылка #{first['id']}" in report and f"ссылка #{second['id']}" in report
        assert "Первые 24 ч: зрелых выборов 1, входов 0" in report
        assert "Первые 24 ч: зрелых выборов 1, входов 1" in report
        assert "накопительные исторические исходы" in report
    check("\n".join(call.args[0] for call in mount.await_args_list))
    for channel, external in (("vk", actor+3), ("max", actor+4)):
        bridge = issue_bridge_token(actor, target_platform=channel, created_from_platform="telegram",
                                    created_from_external_user_id=str(actor))
        register_user_entry(external, platform=channel, external_user_id=str(external), start_payload="bridge_"+bridge)
        payload = ({"object": {"message": {"from_id": external, "peer_id": external, "text": text}}}
                   if channel == "vk" else {"message": {"sender": {"user_id": external},
                    "recipient": {"chat_type": "dialog"}, "body": {"text": text}}})
        actual, pages = admin_growth_budget.handle_native_budget_command(
            platform=channel, payload=payload, extracted={"external_user_id": str(external)}, text=text)
        assert actual == actor
        check("\n".join(page.text for page in pages))
