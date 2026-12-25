from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User

from core.telegram_text import telegram_report_pages
from handlers import admin_inline, admin_release, admin_visual_creatives
from handlers.admin_inline_common import AdminCtx, safe_edit_admin
from handlers.admin_reports import sales_desk, system_checks
from keyboards.inline import kb_staff_menu


def _callback(data: str) -> CallbackQuery:
    user = User(id=700, is_bot=False, first_name="staff")
    msg = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=700, type="private"), from_user=user, text="admin")
    return CallbackQuery(id="callback", from_user=user, chat_instance="local", data=data, message=msg)


def _ctx(roles: set[str], permissions: set[str] | None) -> AdminCtx:
    return AdminCtx(
        uid=700, roles=roles, staff_kb=kb_staff_menu(roles, allowed_perms=permissions),
        is_superadmin=False, allowed_perms=permissions,
    )


def _callbacks(keyboard):
    return [button.callback_data for row in keyboard.inline_keyboard for button in row]


@pytest.mark.asyncio
async def test_marketing_menu_uses_registered_sales_and_creative_owners(monkeypatch):
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", AsyncMock())
    ctx = _ctx({"marketing"}, {"admin:sales", "admin:visual:creative"})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)
    for button in ("admin:sales", "admin:visual:creative"):
        assert _callbacks(ctx.staff_kb).count(button) == 1
        assert button not in _callbacks(kb_staff_menu({"support"}))
        assert button not in _callbacks(kb_staff_menu({"marketing"}, allowed_perms=set()))
    from handlers.admin_inline_reports import _HANDLERS
    assert _HANDLERS["admin:sales"] is sales_desk.run
    assert _HANDLERS["admin:visual:creative"] is admin_visual_creatives.open_panel
    monkeypatch.setattr(admin_visual_creatives, "visual_creative_configuration_snapshot",
                        lambda: {"visual_creative_enabled": False})
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=700, user_id=700))
    await admin_inline.admin_gate(_callback("admin:visual:creative"), state)
    assert "Генерация отключена" in edit.await_args.args[0]
    markup = edit.await_args.kwargs["reply_markup"]
    assert "admin:visual:creative:concepts:image" in _callbacks(markup)
    assert "admin:visual:creative:concepts:video" in _callbacks(markup)
    assert "admin:growth:autopilot:video:list:0" not in _callbacks(markup)
    edit.reset_mock()
    ctx = _ctx({"marketing"}, {"admin:sales"})
    await admin_inline.admin_gate(_callback("admin:visual:creative"), state)
    edit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_route", ["admin:users:today", None])
async def test_back_does_not_restore_revoked_or_unscoped_snapshot(monkeypatch, previous_route):
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", AsyncMock())
    ctx = _ctx({"support"}, {"admin:demo:brief"})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=700, user_id=700))
    previous = {"text": "PRIVATE SNAPSHOT", "kb": None}
    if previous_route is not None:
        previous["callback"] = previous_route
    await state.set_data({"admin_nav_stack": [previous]})
    await admin_inline.admin_gate(_callback("admin:back"), state)
    assert "PRIVATE SNAPSHOT" not in edit.await_args.args[0]
    assert "Выберите доступный раздел" in edit.await_args.args[0]
    assert "admin:users:today" not in _callbacks(edit.await_args.kwargs["reply_markup"])
    assert (await state.get_data())["admin_nav_stack"] == []


@pytest.mark.asyncio
async def test_back_restores_still_authorized_screen_with_fresh_button_filter(monkeypatch):
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", AsyncMock())
    ctx = _ctx({"support"}, {"admin:users:today", "admin:demo:brief"})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=700, user_id=700))
    await safe_edit_admin(_callback("admin:users:today"), state, "Authorized report",
                          reply_markup=kb_staff_menu({"support"}))
    await safe_edit_admin(_callback("admin:demo:brief"), state, "Next report")
    await admin_inline.admin_gate(_callback("admin:back"), state)
    assert "Authorized report" in edit.await_args.args[0]
    callbacks = _callbacks(edit.await_args.kwargs["reply_markup"])
    assert "admin:demo:brief" in callbacks
    assert "admin:demo:full" not in callbacks


@pytest.mark.asyncio
async def test_release_and_system_reports_dispatch_separately_and_chunk(monkeypatch):
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(Message, "answer", answer)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", AsyncMock())
    ctx = _ctx({"admin"}, {"admin:system:checks"})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)
    storage_report = "STORAGE:" + "🙂" * 7000
    monkeypatch.setattr(system_checks, "format_storage_legacy_audit_for_admin", lambda: storage_report)
    monkeypatch.setattr(system_checks, "format_disaster_recovery_status_for_admin", lambda: "RECOVERY")
    monkeypatch.setattr(admin_release, "format_release_control_report", lambda **_: "RELEASE")
    monkeypatch.setattr(admin_release, "format_runtime_contract_report", lambda: "RUNTIME")
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=700, user_id=700))

    await admin_inline.admin_gate(_callback("admin:system:checks"), state)
    pages = [edit.await_args.args[0], *(c.args[0] for c in answer.await_args_list)]
    assert len(pages) > 2
    assert all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in pages)
    assert "".join(pages).split("\n\n", 1)[1] == storage_report + "\n\nRECOVERY"

    edit.reset_mock()
    await admin_inline.admin_gate(_callback("admin:release:gate"), state)
    edit.assert_not_awaited()
    answer.reset_mock()
    await admin_release.release_control_cmd(_callback("admin:release:gate").message)
    answer.assert_awaited_once_with("Недоступно.")
    ctx = _ctx({"admin"}, {"admin:release:gate"})
    await admin_inline.admin_gate(_callback("admin:release:gate"), state)
    assert edit.await_args.args[0].endswith("RELEASE\n\nRUNTIME")
    answer.reset_mock()
    await admin_release.release_control_cmd(_callback("admin:release:gate").message)
    answer.assert_awaited_once_with("RELEASE\n\nRUNTIME")


def test_report_splitter_preserves_long_line_and_unicode():
    text = "Заголовок\n" + "🙂" * 6000 + "\nИтог"
    pages = telegram_report_pages(text)
    assert "".join(pages) == text
    assert all(0 < len(page.encode("utf-16-le")) // 2 <= 3900 for page in pages)

def test_report_splitter_boundary_does_not_overflow_after_early_newline():
    # A two-unit character after a one-unit early newline cannot fit in
    # the partial next page unless the newline preference is suppressed.
    text = "\n" + "x" * 3899 + "🙂"
    pages = telegram_report_pages(text)
    assert "".join(pages) == text
    assert all(0 < len(page.encode("utf-16-le")) // 2 <= 3900 for page in pages)


@pytest.mark.asyncio
async def test_creative_workspace_button_reads_actual_current_price_and_returns(monkeypatch):
    from services.admin_permissions import GROWTH_AD_CREATIVE_PERMISSION, required_permission_for_callback
    from services.practice_package_prices import change_price, current_price

    for key in ("VISUAL_CREATIVE_ENABLED", "VISUAL_CREATIVE_STUDIO_ENABLED", "VISUAL_GATEWAY_URL",
                "VISUAL_GATEWAY_TOKEN", "VISUAL_DEPLOYMENT_COUNTRY"):
        monkeypatch.delenv(key, raising=False)
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", AsyncMock())
    permissions = {"admin:visual:creative", "admin:growth:autopilot", GROWTH_AD_CREATIVE_PERMISSION}
    ctx = _ctx({"marketing"}, permissions)
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)
    monkeypatch.setattr(admin_visual_creatives, "_can_access_creative_workspace", lambda uid: uid == 700)
    # Any gateway generation would violate the local workflow.
    paid = AsyncMock(side_effect=AssertionError("paid gateway must not be called"))
    monkeypatch.setattr(admin_visual_creatives, "submit_metrotherapy_studio_variant", paid)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=700, user_id=700))
    await admin_inline.admin_gate(_callback("admin:visual:creative"), state)
    assert "Генерация отключена" in edit.await_args.args[0]
    assert "admin:growth:autopilot:video:list:0" in _callbacks(edit.await_args.kwargs["reply_markup"])
    route = "admin:visual:creative:concepts:video"
    assert required_permission_for_callback(route) == "admin:visual:creative"
    await admin_inline.admin_gate(_callback(route), state)
    text = edit.await_args.args[0]
    assert f"{current_price('practice_start_7').rub} ₽" in text
    assert "длительность 8 с" in text
    assert "не оплачены" in text
    assert "admin:visual:creative" in _callbacks(edit.await_args.kwargs["reply_markup"])
    # The next local concept must read the actual changed catalog price; the
    # already-presented text is a historical copy, not silently rewritten.
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    price = current_price("practice_start_7")
    assert change_price("practice_start_7", expected=price, rub=price.rub + 137, xtr=price.xtr, changed_by=700)
    await admin_inline.admin_gate(_callback(route), state)
    assert f"{price.rub + 137} ₽" in edit.await_args.args[0]
    assert f"{price.rub} ₽" in text
    paid.assert_not_called()
    edit.reset_mock()
    await admin_inline.admin_gate(_callback("admin:visual:creative"), state)
    assert "Подготовка без внешней генерации доступна" in edit.await_args.args[0]
    ctx = _ctx({"marketing"}, {"admin:growth:autopilot"})
    edit.reset_mock()
    await admin_inline.admin_gate(_callback(route), state)
    edit.assert_not_awaited()
