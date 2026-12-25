from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.events import log_runtime_event
from services.growth_autopilot import _verified_acquisition_snapshot, build_growth_autopilot_snapshot
from services.growth_conversion_event_bridge import event_conversion_bridge_snapshot, run_event_conversion_bridge_once
from services.growth_conversion_runtime_report import build_local_conversion_export, build_local_creative_review, format_event_bridge_status
from services.roles import grant_role

OWNER = 98112010


def _mature_entry(platform: str, user: int, campaign: str):
    link = create_ad_link("yandex_direct", campaign=campaign, creative="one")
    ticket = growth.issue_measurement_ticket(link["payload"], platform=platform)
    assert growth.redeem_measurement_ticket(user, platform=platform, token=ticket)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND meta LIKE ?",
                     ((datetime.now(timezone.utc)-timedelta(days=2)).isoformat(), f'%"{campaign}"%'))
    return link


@pytest.mark.parametrize("platform", ["telegram", "vk", "max"])
def test_owner_readback_waits_for_real_engagement_bridge(platform):
    grant_role(OWNER, "marketing")
    _mature_entry(platform, OWNER+1, "waiting_"+platform)
    log_runtime_event(OWNER+1, event_type="audio_listened", source=platform,
                      payload={"sequence_key":"demo", "source":"manual_confirmed"})
    log_runtime_event(OWNER+1, event_type="sub_menu_open", source=platform, payload={})
    summary = _verified_acquisition_snapshot("all")
    assert not summary["complete"] and summary["bridge_pending_choices"] == 1
    assert event_conversion_bridge_snapshot()["pending_events"]
    assert "ожидают обработки" in format_event_bridge_status(event_conversion_bridge_snapshot())
    with pytest.raises(ValueError, match="Ещё не обработаны"):
        build_local_conversion_export("all", staff_id=OWNER)
    review, more = build_local_creative_review("all", staff_id=OWNER)
    assert not more and "Ещё не обработаны" in review and "Проверить доставку демо" not in review
    assert not build_growth_autopilot_snapshot("all")["verified_acquisition"]["complete"]

    # An intermediate cursor must not make a partly drained cohort look final.
    result = run_event_conversion_bridge_once(batch_size=1)
    assert result.processed == 1
    assert not _verified_acquisition_snapshot("all")["complete"]
    assert run_event_conversion_bridge_once(batch_size=500).processed == 2
    summary = _verified_acquisition_snapshot("all")
    assert summary["complete"] and summary["bridge_pending_choices"] == 0
    cohort = summary["items"][0]
    assert (cohort["mature_demo_ack"], cohort["mature_tariff_open"]) == (1, 1)
    assert not event_conversion_bridge_snapshot()["pending_events"]
    assert "ожидают обработки" not in format_event_bridge_status(event_conversion_bridge_snapshot())
    assert b"waiting_"+platform.encode() in build_local_conversion_export("all", staff_id=OWNER)
    review, _ = build_local_creative_review("all", staff_id=OWNER)
    assert "Демо 1" in review and "тарифы 1" in review


def test_scoped_report_does_not_wait_for_unrelated_or_withdrawn_visitor():
    grant_role(OWNER, "marketing")
    active = _mature_entry("telegram", OWNER+1, "active")
    _mature_entry("max", OWNER+2, "withdrawn")
    log_runtime_event(OWNER+3, event_type="sub_menu_open", source="telegram", payload={})
    log_runtime_event(OWNER+2, event_type="sub_menu_open", source="max", payload={})
    assert growth.record_measured_start_safe(OWNER+2, platform="max", payload="acq_none")
    # Global maintenance status may be pending without any live consented
    # acquisition in scope awaiting conversion work.
    assert event_conversion_bridge_snapshot()["pending_events"]
    assert _verified_acquisition_snapshot("all")["complete"]
    scoped = _verified_acquisition_snapshot("all", link=active)
    assert scoped["complete"] and scoped["mature_choices"] == 1


def test_scoped_report_waits_only_for_receipt_current_at_event():
    first = _mature_entry("telegram", OWNER+1, "first")
    second = _mature_entry("telegram", OWNER+1, "second")
    log_runtime_event(OWNER+1, event_type="sub_menu_open", source="telegram", payload={})
    assert _verified_acquisition_snapshot("all", link=first)["complete"]
    assert _verified_acquisition_snapshot("all", link=second)["bridge_pending_choices"] == 1
    assert run_event_conversion_bridge_once(batch_size=500).inserted == 3
    assert _verified_acquisition_snapshot("all", link=first)["items"][0]["mature_tariff_open"] == 0
    assert _verified_acquisition_snapshot("all", link=second)["items"][0]["mature_tariff_open"] == 1


def test_legacy_counter_display_does_not_claim_conversion_or_cost():
    from services.growth_creative_diagnostics import build_creative_diagnostics, format_creative_diagnostics

    labels = {"source":"partner", "campaign":"example", "creative":"one"}
    summary = build_creative_diagnostics(ad_links={"latest":[{**labels,"ad_spend":"100rub"}]},
        event_rows=[{"name":"ad_click_redirect","meta":labels}, {"name":"payment_success","meta":labels}])
    report = "\n".join(format_creative_diagnostics(summary))
    assert "CPC/CPP нельзя" in report and "CPC≈" not in report and "CPP≈" not in report


@pytest.mark.asyncio
async def test_real_private_owner_callback_pending_and_readback(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.types import Message
    from handlers.admin_reports import growth_autopilot as ui
    from services.growth_autopilot import _provider_link_report, build_growth_autopilot_report

    grant_role(OWNER, "marketing")
    link = _mature_entry("vk", OWNER+1, "ui_pending")
    log_runtime_event(OWNER+1, event_type="sub_menu_open", source="vk", payload={})
    msg = MagicMock(spec=Message)
    msg.chat = SimpleNamespace(type="private")
    msg.answer_document = AsyncMock()
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=OWNER))
    ctx = SimpleNamespace(uid=OWNER)
    buttons = {b.text: b.callback_data for row in ui._conversion_kb("all").inline_keyboard for b in row}
    csv_button = buttons["📥 Локальная сверка CSV"]
    review_button = buttons["🎯 Анализ креативов и мессенджеров"]
    cb.data = csv_button
    assert await ui.run(cb, None, ctx, None)
    assert "Ещё не обработаны" in answer.await_args.args[1] and msg.answer_document.await_count == 0
    cb.data = review_button
    assert await ui.run(cb, None, ctx, None)
    assert "Ещё не обработаны" in edit.await_args.args[1]
    report = build_growth_autopilot_report("all")
    assert "промежуточные числа скрыты" in report
    assert "оплаченные переходы:" not in report
    # Simulated readback of registered Direct link, not an external call.
    old = (datetime.now(timezone.utc)-timedelta(days=3)).isoformat()
    cabinet = SimpleNamespace(observed_measurement_link=lambda _: {**link,"created_at":old})
    now = datetime.now(timezone.utc).date()
    statement = _provider_link_report(cabinet, 765, now-timedelta(days=3), now)
    assert "Ещё не обработаны" in statement[0]

    assert run_event_conversion_bridge_once(batch_size=500).inserted == 2
    cb.data = csv_button
    assert await ui.run(cb, None, ctx, None)
    assert b"ui_pending" in msg.answer_document.await_args.args[0].data
    cb.data = review_button
    assert await ui.run(cb, None, ctx, None)
    assert "тарифы 1" in edit.await_args.args[1]
    assert "открыли тариф: 1" in "\n".join(_provider_link_report(cabinet, 765, now-timedelta(days=3), now))


def test_event_visible_below_high_water_is_pending_then_recovered():
    grant_role(OWNER, "marketing")
    link = _mature_entry("vk", OWNER+1, "late_visibility")
    now = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        conn.execute("INSERT INTO events(id,user_id,name,meta,created_at,source) VALUES(1000,?,'sub_menu_open','{}',?,'vk')", (OWNER+2,now))
    assert run_event_conversion_bridge_once().last_event_id == 1000
    # Explicit SQLite IDs model distinct PostgreSQL sequence allocation and
    # commit visibility; the real concurrent PG proof belongs to CI smoke.
    with db() as conn:
        conn.execute("INSERT INTO events(id,user_id,name,meta,created_at,source) VALUES(999,?,'sub_menu_open','{}',?,'vk')", (OWNER+1,now))
    pending = _verified_acquisition_snapshot("all", link=link)
    assert not pending["complete"] and pending["bridge_pending_choices"] == 1
    assert event_conversion_bridge_snapshot()["pending_events"]
    result = run_event_conversion_bridge_once(batch_size=1)
    assert result.processed == result.inserted == 1 and result.last_event_id == 1000
    assert not run_event_conversion_bridge_once().processed
    final = _verified_acquisition_snapshot("all", link=link)
    assert final["complete"] and final["items"][0]["mature_tariff_open"] == 1
    with db() as conn:
        marker = conn.execute("SELECT growth_conversion_processed FROM events WHERE id=999").fetchone()[0]
        count = conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE external_event_id='events:999'").fetchone()[0]
    assert marker == count == 1


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_bot_start_and_checkout_project_once_and_remain_blocked(channel):
    from services.checkout_telemetry import record_payment_started
    from services.growth_conversion_hub import conversion_hub_snapshot

    uid = OWNER + 99
    _mature_entry(channel, uid, "confirmed_start_checkout")
    record_payment_started(uid, provider="yookassa", source=channel, package_id="demo-package",
                           amount=700, currency="RUB", transport="provider_redirect")
    # An unconfirmed event cannot invent a checkout conversion.
    log_runtime_event(uid, event_type="payment_started", source=channel, payload={})
    assert run_event_conversion_bridge_once(batch_size=500).inserted == 2
    assert run_event_conversion_bridge_once(batch_size=500).processed == 0
    with db() as conn:
        rows = conn.execute(
            "SELECT conversion_type,source_platform,amount_minor,measurement_scope,dispatch_allowed FROM growth_conversion_outbox "
            "WHERE user_id=? ORDER BY id", (uid,),
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("bot_start", channel, 0, "first_party_link_v2", 0),
            ("payment_started", channel, 0, "first_party_link_v2", 0),
        ]
        # Restart/replay from durable event marker loss still uses stable keys.
        conn.execute("UPDATE events SET growth_conversion_processed=0 WHERE user_id=?", (uid,))
    replay = run_event_conversion_bridge_once(batch_size=500)
    assert (replay.inserted, replay.duplicates) == (0, 2)
    result = conversion_hub_snapshot("all")
    assert result["counts"]["bot_start"] == result["counts"]["payment_started"] == 1
    assert not result["counts"].get("payment_success")
    for provider in result["external_delivery"].values():
        assert provider["status"] == "blocked" and provider["blocked_local_previews"] == 2
        assert provider["eligible"] == provider["submitted"] == provider["confirmed"] == 0


def test_forged_or_bad_timestamp_start_does_not_poison_later_valid_events():
    from services.growth_conversion_hub import conversion_hub_snapshot

    uid = OWNER + 98
    link = _mature_entry("telegram", uid, "bad_timestamp")
    with db() as conn:
        conn.execute("UPDATE events SET created_at='not-a-date' WHERE user_id=? AND name='funnel_start_command'", (uid,))
    log_runtime_event(uid, event_type="funnel_start_command", source="telegram",
                      correlation_id="growth-measurement:"+"f"*64,
                      payload={**link, "measurement_scope": "first_party_link_v2"})
    _mature_entry("telegram", uid+1, "valid_after_bad")
    result = run_event_conversion_bridge_once(batch_size=500)
    assert (result.processed, result.inserted, result.error) == (3, 1, "")
    assert conversion_hub_snapshot("all")["counts"]["bot_start"] == 1
    assert not event_conversion_bridge_snapshot()["pending_events"]
