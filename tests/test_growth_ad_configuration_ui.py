from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import requests

from handlers import admin_growth_placement_preview as ui
from handlers.admin_inline_common import AdminCtx
from handlers.admin_reports import growth_autopilot
from services.admin_permissions import required_permission_for_callback
from services.roles import grant_role, revoke_role

OWNER = 98122041


def _context() -> AdminCtx:
    return AdminCtx(uid=OWNER, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                    allowed_perms={"admin:growth:autopilot"})


@pytest.fixture()
def scenario(monkeypatch):
    edit, alert = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", alert)

    def forbidden(*args, **kwargs):
        pytest.fail("Demonstration must not access a provider transport")

    monkeypatch.setattr(requests, "get", forbidden)
    monkeypatch.setattr(requests, "post", forbidden)
    monkeypatch.setattr(requests, "put", forbidden)
    monkeypatch.setattr(requests, "delete", forbidden)
    monkeypatch.setattr(requests.sessions.Session, "request", forbidden)
    grant_role(OWNER, "marketing")
    cb = SimpleNamespace(data=ui.PREFIX, message=SimpleNamespace(chat=SimpleNamespace(type="private")),
                         from_user=SimpleNamespace(id=OWNER))

    def buttons():
        return [b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]

    async def open_callback(callback=None):
        cb.data = callback or ui.PREFIX
        assert await growth_autopilot.run(cb, None, _context(), None)
        return edit.await_args.args[1] if edit.await_args else None

    async def click(label):
        matches = [b for b in buttons() if b.text.startswith(label)]
        assert len(matches) == 1
        assert len(matches[0].callback_data.encode()) <= 64
        assert required_permission_for_callback(matches[0].callback_data) == "admin:growth:autopilot"
        return await open_callback(matches[0].callback_data)

    return SimpleNamespace(cb=cb, open=open_callback, click=click, edit=edit, alert=alert, buttons=buttons)


@pytest.mark.asyncio
async def test_real_growth_menu_configures_direct_max_with_chooser_without_write(scenario):
    from services.growth_apply_gateway import apply_gateway_snapshot

    assert ui.PREFIX in {button.callback_data for row in growth_autopilot._kb("week").inline_keyboard for button in row}
    before = apply_gateway_snapshot()
    assert "Демонстрационная конфигурация" in await scenario.open()
    assert "рекламную систему" in await scenario.click("Россия")
    assert "место размещения" in await scenario.click("Яндекс Директ")
    assert any("MAX · API не подтверждён" == b.text for b in scenario.buttons())
    assert "Куда направлять" in await scenario.click("MAX ·")
    result = await scenario.click("Выбор мессенджера")
    assert "Яндекс Директ → MAX → Выбор мессенджера пользователем" in result
    assert "Реальное исполнение: ЗАБЛОКИРОВАНО" in result
    assert "наличие размещения в кабинете не доказывает доступность отдельного API" in result
    assert "Создание по API: не подтверждён" in result
    assert "Поддержка через рекламный кабинет" in result
    assert "Фактическая доступность в подключённом кабинете: не подтверждён" in result
    assert apply_gateway_snapshot() == before
    assert all(not any(word in b.callback_data for word in ("apply:", "draft:", "launch:", "execute", "confirm"))
               for b in scenario.buttons())
    assert "Куда направлять" in await scenario.click("⬅️ Предыдущий шаг")
    assert "Яндекс Директ → MAX → Бот Telegram" in await scenario.click("Бот Telegram")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,placement", [("Telegram Ads", "Telegram ·"), ("Яндекс Директ", "Telegram ·")])
async def test_russia_telegram_ad_placement_explicitly_blocked(scenario, provider, placement):
    await scenario.open()
    await scenario.click("Россия")
    if provider == "Telegram Ads":
        assert any("Telegram Ads — отключено для РФ" == b.text for b in scenario.buttons())
    await scenario.click(provider)
    assert any("Telegram · запрещено для РФ" == b.text for b in scenario.buttons())
    await scenario.click(placement)
    result = await scenario.click("Бот MAX")
    assert "Рекламное размещение в Telegram для РФ запрещено" in result
    assert "Бот MAX" in result and "ЗАБЛОКИРОВАНО" in result


@pytest.mark.asyncio
async def test_advertising_placement_is_independent_from_bot_destination(scenario):
    await scenario.open()
    await scenario.click("Россия")
    await scenario.click("Яндекс Директ")
    await scenario.click("Поиск Яндекса")
    result = await scenario.click("Бот Telegram")
    assert "Яндекс Директ → Поиск Яндекса → Бот Telegram" in result
    assert "Рекламное размещение в Telegram для РФ запрещено" not in result
    assert "Прямое направление в бот требует" in result
    assert "Формат выбранного назначения (общий контракт): не подтверждён" in result
    assert "Реальное исполнение: ЗАБЛОКИРОВАНО" in result


@pytest.mark.asyncio
async def test_auto_does_not_invent_supported_or_legal_inventory(scenario, monkeypatch):
    monkeypatch.delenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", raising=False)
    await scenario.open()
    await scenario.click("Россия")
    await scenario.click("Яндекс Директ")
    await scenario.click("Автоматический выбор")
    text = await scenario.click("Сайт Метротерапии")
    assert "Кандидаты по контракту API: Поиск Яндекса" in text
    assert "Разрешённых к фактическому запуску площадок не подтверждено" in text
    await scenario.click("Выбрать заново")
    await scenario.click("Казахстан")
    await scenario.click("Яндекс Директ")
    await scenario.click("Автоматический выбор")
    assert "Кандидаты по контракту API: нет" in await scenario.click("Сайт Метротерапии")


@pytest.mark.asyncio
async def test_non_ru_country_does_not_activate_telegram_ads(scenario):
    await scenario.open()
    await scenario.click("Казахстан")
    assert any("Telegram Ads — отключено" == b.text for b in scenario.buttons())
    await scenario.click("Telegram Ads")
    await scenario.click("Telegram ·")
    text = await scenario.click("Сайт Метротерапии")
    assert "Telegram Ads отключён" in text
    assert "Реальное исполнение: ЗАБЛОКИРОВАНО" in text


@pytest.mark.asyncio
async def test_revoked_role_or_malformed_callback_does_not_show_preview(scenario):
    await scenario.open()
    count = scenario.edit.await_count
    await scenario.open(f"{ui.PREFIX}:view:RU:y:v:t")  # VK placement not in Direct catalog.
    assert "не подтверждена" in scenario.alert.await_args.args[1]
    await scenario.open(f"{ui.PREFIX}:view:QQ:y:m:t")
    assert "не подтверждена" in scenario.alert.await_args.args[1]
    revoke_role(OWNER, "marketing")
    await scenario.open(f"{ui.PREFIX}:view:RU:y:m:t")
    assert "Нет доступа" in scenario.alert.await_args.args[1]
    assert scenario.edit.await_count == count


@pytest.mark.asyncio
async def test_group_and_mismatched_sender_denied(scenario):
    scenario.cb.message.chat.type = "group"
    await scenario.open()
    assert "личном чате" in scenario.alert.await_args.args[1]
    scenario.cb.message.chat.type = "private"
    scenario.cb.from_user.id = OWNER+1
    await scenario.open()
    assert "Нет доступа" in scenario.alert.await_args.args[1]
    assert not scenario.edit.await_count
