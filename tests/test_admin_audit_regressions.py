from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from handlers import admin as admin_handler
from handlers import admin_inline
from keyboards import inline


@pytest.mark.asyncio
async def test_admin_grant_failure_never_reports_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_inline, "is_superadmin", lambda _uid: True)
    monkeypatch.setattr(
        admin_inline,
        "_grant_admin_role_sync",
        lambda _target_id: (_ for _ in ()).throw(RuntimeError("db unavailable")),
    )

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=1),
        text="42",
        user_shared=None,
        forward_from=None,
        answer=AsyncMock(),
    )
    state = SimpleNamespace(clear=AsyncMock())

    await admin_inline.admin_add_admin_input(message, state)

    bodies = [str(call.args[0]) for call in message.answer.await_args_list]
    assert any("Не удалось добавить администратора" in body for body in bodies)
    assert all("✅ Добавил администратора" not in body for body in bodies)
    state.clear.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_gate_blocks_stale_callback_before_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = SimpleNamespace(
        roles={"marketing"},
        staff_kb=SimpleNamespace(inline_keyboard=[]),
        is_superadmin=False,
        allowed_perms={"admin:funnel"},
    )
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)

    async def no_back(_cb, _state):
        return False

    answer = AsyncMock()
    monkeypatch.setattr(admin_inline, "admin_nav_back", no_back)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", answer)
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=7),
        data="admin:money:payment:42",
    )

    await admin_inline.admin_gate(callback, SimpleNamespace())

    answer.assert_awaited_once()
    assert answer.await_args.kwargs["show_alert"] is True
    assert "отозван" in answer.await_args.args[1]


@pytest.mark.asyncio
async def test_admin_grant_success_is_verified_before_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_inline, "is_superadmin", lambda _uid: True)
    monkeypatch.setattr(admin_inline, "_grant_admin_role_sync", lambda _target_id: None)
    monkeypatch.setattr(admin_inline, "get_staff_roles", lambda _target_id: {"admin"})

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=1),
        text="42",
        user_shared=None,
        forward_from=None,
        answer=AsyncMock(),
    )
    state = SimpleNamespace(clear=AsyncMock())

    await admin_inline.admin_add_admin_input(message, state)

    bodies = [str(call.args[0]) for call in message.answer.await_args_list]
    assert any("✅ Добавил администратора: 42" in body for body in bodies)
    state.clear.assert_awaited_once()


def test_main_menu_uses_current_staff_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import admin

    roles = set()
    monkeypatch.setattr(admin, "is_superadmin", lambda _uid: False)
    monkeypatch.setattr(admin, "_roles_for", lambda _uid: roles)

    def has_panel(keyboard):
        return any(button.callback_data == "admin:menu"
                   for row in keyboard.inline_keyboard for button in row)

    assert not has_panel(inline.kb_main(42))
    roles.add("analyst")
    granted = inline.kb_main(42)
    assert has_panel(granted)
    assert not has_panel(inline.kb_main(None))
    roles.clear()
    assert not has_panel(inline.kb_main(42))
    assert has_panel(granted)


@pytest.mark.asyncio
async def test_admin_command_opens_panel_for_delegated_staff(monkeypatch: pytest.MonkeyPatch) -> None:
    keyboard = SimpleNamespace(inline_keyboard=[])
    monkeypatch.setattr(admin_handler, "is_staff", lambda _uid: True)
    monkeypatch.setattr(
        admin_inline,
        "_load_admin_ctx",
        lambda _uid: SimpleNamespace(staff_kb=keyboard),
    )
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=77),
        answer=AsyncMock(),
    )

    await admin_handler.admin_cmd(message)

    message.answer.assert_awaited_once()
    assert message.answer.await_args.kwargs["reply_markup"] is keyboard
