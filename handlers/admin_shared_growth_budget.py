"""Existing Growth admin navigation for one global budget policy."""
from __future__ import annotations

import asyncio
from secrets import token_hex
from time import time
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit_report
from handlers.admin_inline_states import AdminManageState
from services import admin_growth_budget_ui as budget

PREFIX = "admin:growth:autopilot:sharedbudget"
_KEY = "admin_shared_growth_budget"
_STATE = AdminManageState.waiting_shared_growth_budget
_BACK = "admin:growth:autopilot:campaigns"


def _button(text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{PREFIX}:{suffix}")


def menu_button() -> InlineKeyboardButton:
    return _button("💰 Общий недельный бюджет", "menu")


def _keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[*rows,
        [_button("⬅️ Общий бюджет", "menu"), InlineKeyboardButton(text="К рекламе", callback_data=_BACK)]])


def _menu() -> InlineKeyboardMarkup:
    return _keyboard(
        [_button("Изменить недельный бюджет", "edit")],
        [_button("Изменить раздельный лимит", "cap")],
        [_button("Фактические расходы", "expenses"), _button("Распределение", "allocations")],
        [_button("История изменений", "history")],
        [InlineKeyboardButton(text="Эффективность рекламы", callback_data="admin:growth:autopilot:report:week")],
        [_button("⏸ Блокировать новые расходы", "stop"), _button("Снять блокировку", "unblock")],
        [_button("Заявки на остановку всех активных кампаний", "pauseall")],
        [_button("Статус остановки", "stopstatus:0")],
        [InlineKeyboardButton(text="Отдельная заявка на остановку", callback_data="admin:growth:autopilot:pause:list:0")],
    )


async def _close(state: FSMContext) -> None:
    await state.update_data({_KEY: None})
    if await state.get_state() == _STATE.state:
        await state.set_state(None)


def _confirmation(nonce: str) -> InlineKeyboardMarkup:
    return _keyboard([_button("Подтвердить изменение", f"confirm:{nonce}"), _button("Отмена", f"cancel:{nonce}")])


def _private(message: Any) -> bool:
    return getattr(getattr(message, "chat", None), "type", None) == "private"


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    if not _private(cb.message) or cb.from_user.id != ctx.uid:
        await safe_answer_callback(cb, "Доступно только авторизованному владельцу в личном чате.", show_alert=True)
        return True
    suffix = (cb.data or "").removeprefix(PREFIX + ":")
    action, _, value = suffix.partition(":")
    try:
        if action in {"menu", "expenses", "allocations", "history"} and not value:
            snapshot = await asyncio.to_thread(budget.read_snapshot, ctx.uid)
            await _close(state)
            await safe_edit_report(cb, budget.format_snapshot(snapshot, view=action), reply_markup=_menu())
        elif action == "stopstatus" and value in {"0", "1", "2", "3"}:
            result = await asyncio.to_thread(budget.read_stop_status, ctx.uid, int(value))
            await _close(state)
            nav = []
            if result["page"] > 0:
                nav.append(_button("⬅️ Новее", f"stopstatus:{result['page']-1}"))
            if result["page"]+1 < result["count"]:
                nav.append(_button("Старее ➡️", f"stopstatus:{result['page']+1}"))
            markup = _keyboard(nav) if nav else _keyboard()
            await safe_edit_report(cb, budget.format_stop_status(result), reply_markup=markup)
        elif action in {"edit", "cap"} and not value:
            await asyncio.to_thread(budget.require_access, ctx.uid, action="set")
            if await state.get_state() not in (None, _STATE.state):
                raise budget.BudgetAdminError("Завершите или отмените текущее административное действие.")
            message = cb.message
            if not isinstance(message, Message):
                raise budget.BudgetAdminError("Откройте свежий экран бюджета.")
            prompt = await message.answer(("Ответьте: day 1000, month 20000, provider:yandex_direct 3000, campaign:123 1000, product:audio 1000, generation 100; off удаляет локальный лимит." if action == "cap" else "Ответьте на это сообщение новой общей суммой в неделю с НДС, например 5000,50 ₽ (без знака ₽)."),
                                          reply_markup=ForceReply())
            await state.set_state(_STATE)
            await state.update_data({_KEY: {"actor": ctx.uid, "reply_to": prompt.message_id, "expires": time()+300, "op": action}})
        elif action in {"stop", "unblock", "pauseall"} and not value:
            if await state.get_state() not in (None, _STATE.state):
                raise budget.BudgetAdminError("Завершите или отмените текущее административное действие.")
            text, signed = await asyncio.to_thread(budget.make_preview, ctx.uid, "telegram", action=action)
            nonce = token_hex(8)
            await state.set_state(_STATE)
            await state.update_data({_KEY: {"actor": ctx.uid, "nonce": nonce, "signed": signed}})
            await safe_edit_report(cb, text, reply_markup=_confirmation(nonce))
        elif action in {"confirm", "cancel"} and value:
            flow = (await state.get_data()).get(_KEY)
            if (await state.get_state() != _STATE.state or not isinstance(flow, dict)
                    or flow.get("actor") != ctx.uid or flow.get("nonce") != value):
                raise budget.BudgetAdminError("Подтверждение устарело. Откройте бюджет заново.")
            if action == "cancel":
                await _close(state)
                await safe_edit_report(cb, "Изменение отменено.", reply_markup=_menu())
            else:
                result = await asyncio.to_thread(budget.confirm, ctx.uid, "telegram", flow["signed"])
                await _close(state)
                await safe_edit_report(cb, budget.format_confirmation_result(result), reply_markup=_menu())
        else:
            raise budget.BudgetAdminError("Откройте свежий экран бюджета.")
    except PermissionError:
        await _close(state)
        await safe_answer_callback(cb, "Нет права на это действие.", show_alert=True)
    except budget.BudgetAdminError as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
    return True


async def handle_text(message: Message, state: FSMContext) -> None:
    flow = (await state.get_data()).get(_KEY)
    if (not _private(message) or not message.from_user or not message.text
            or not isinstance(flow, dict) or flow.get("actor") != message.from_user.id
            or not flow.get("reply_to") or getattr(message.reply_to_message, "message_id", None) != flow["reply_to"]):
        return
    if not isinstance(flow.get("expires"), (int, float)) or flow["expires"] <= time():
        await _close(state)
        await message.answer("Запрос суммы устарел. Откройте общий бюджет заново.")
        return
    try:
        if flow.get("op") == "cap":
            selector, amount = budget.parse_limit(message.text)
            text, signed = await asyncio.to_thread(budget.make_preview, message.from_user.id, "telegram",
                                                   action="cap", amount=amount, selector=selector)
        else:
            amount = budget.parse_amount(message.text)
            text, signed = await asyncio.to_thread(budget.make_preview, message.from_user.id, "telegram",
                                                   action="set", amount=amount)
        nonce = token_hex(8)
        await state.update_data({_KEY: {"actor": message.from_user.id, "nonce": nonce, "signed": signed}})
        await message.answer(text, reply_markup=_confirmation(nonce))
    except PermissionError:
        await _close(state)
        await message.answer("Нет права на изменение общего бюджета.")
    except budget.BudgetAdminError as exc:
        prompt = await message.answer(str(exc) + " Повторите ввод суммы в этом ответе.", reply_markup=ForceReply())
        await state.update_data({_KEY: {"actor": message.from_user.id, "reply_to": prompt.message_id, "expires": time()+300, "op": flow.get("op")}})
