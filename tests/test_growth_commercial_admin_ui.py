from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from handlers.admin_inline_common import AdminCtx
from handlers.admin_reports import growth_autopilot as ui
from services import growth_apply_gateway, growth_autopilot, growth_conversion_runtime_report, growth_vk_campaigns
from services.growth_yandex_campaigns import CampaignBlocked


def ctx():
    return AdminCtx(uid=101, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                    allowed_perms={"admin:growth:autopilot"})


def callback(data, private=True):
    return SimpleNamespace(data=data, message=SimpleNamespace(chat=SimpleNamespace(type="private" if private else "group")))


@pytest.mark.asyncio
async def test_new_admin_read_routes_use_existing_owners_and_private_surfaces(monkeypatch):
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    metrika = Mock(return_value="Метрика · только чтение")
    monkeypatch.setattr(growth_conversion_runtime_report, "build_metrika_admin_report", metrika)
    cb = callback("admin:growth:autopilot:metrika:week")
    assert await ui.run(cb, None, ctx(), None)
    metrika.assert_called_once_with("week", staff_id=101)
    assert "только чтение" in edit.await_args.args[1]
    await ui.run(callback(cb.data, False), None, ctx(), None)
    assert metrika.call_count == 1 and answer.await_count == 1
    cycle = Mock(return_value="Коммерческий цикл · observe")
    monkeypatch.setattr(growth_autopilot, "build_growth_cycle_report", cycle)
    assert await ui.run(callback("admin:growth:autopilot:cycle"), None, ctx(), None)
    cycle.assert_called_once_with()
    assert "observe" in edit.await_args.args[1]


@pytest.mark.asyncio
async def test_provider_inventory_only_offers_manageable_readback_and_vk_reports_blocked(monkeypatch):
    edit = AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    inventory = Mock(return_value={"campaigns": [
        {"campaign_id": 17, "name": "Allowed", "manageable": True},
        {"campaign_id": 18, "name": "Inventory only", "manageable": False},
    ]})
    insights = Mock(return_value={"since": "2026-12-01", "until": "2026-12-07", "state": "ON",
                                  "moderation": "ACCEPTED", "totals": {"impressions": 100, "clicks": 5,
                                  "spend_minor": 50, "ctr_pct": 5.0, "cpc_minor": 10.0}})
    monkeypatch.setattr(growth_apply_gateway, "read_provider_campaign_inventory", inventory)
    monkeypatch.setattr(growth_apply_gateway, "read_provider_campaign_insights", insights)
    assert await ui.run(callback("admin:growth:autopilot:inv:0"), None, ctx(), None)
    inventory.assert_called_once_with(staff_id=101, provider="yandex_direct")
    markup = edit.await_args.kwargs["reply_markup"]
    callbacks = [b.callback_data for r in markup.inline_keyboard for b in r]
    assert "admin:growth:autopilot:insights:17" in callbacks
    assert "admin:growth:autopilot:insights:18" not in callbacks
    assert all(len(value.encode("utf-8")) <= 64 for value in callbacks)
    assert await ui.run(callback("admin:growth:autopilot:insights:17"), None, ctx(), None)
    insights.assert_called_once_with(staff_id=101, provider="yandex_direct", campaign_id=17, days=7)
    assert "показы 100" in edit.await_args.args[1]
    assert "не подтверждение покупок" in edit.await_args.args[1]
    inventory.side_effect = CampaignBlocked("private provider error")
    assert await ui.run(callback("admin:growth:autopilot:inv:0"), None, ctx(), None)
    assert "никаких изменений" in edit.await_args.args[1].lower()
    assert "private provider error" not in edit.await_args.args[1]
    monkeypatch.setattr(growth_autopilot, "_require_provider_report", Mock(return_value=False))
    monkeypatch.setattr(growth_vk_campaigns, "configuration_status", Mock(return_value={
        "enabled": True, "credentials_configured": True, "read_supported": False, "write_supported": False}))
    assert await ui.run(callback("admin:growth:autopilot:vkads"), None, ctx(), None)
    assert "Чтение и запись заблокированы" in edit.await_args.args[1]
    assert "Расходы неизвестны; это не ноль" in edit.await_args.args[1]
    assert "расходов нет" not in edit.await_args.args[1].lower()
