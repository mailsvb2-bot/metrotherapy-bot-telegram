"""Administrative flow for the public catalog, under the existing Tariffs permission."""
from __future__ import annotations

import asyncio
import re
from uuid import uuid4

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from core.callbacks import ADMIN_TARIFFS
from handlers.admin_inline_common import safe_edit_admin
from handlers.admin_inline_states import AdminManageState
from services.practice_package_prices import PackagePrice, change_price, current_price, price_snapshot, recent_price_changes
from services.practice_token_contract import package_by_id, public_practice_packages, telegram_stars_pricing_mode

PREFIX = "admin:tariffs:public"
_SESSION = "public_package_price"
_INPUT = re.compile(r"([0-9]{1,7})\s+([0-9]{1,6})")


def _back() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text="⬅️ Отмена", callback_data=PREFIX)]


async def clear_price_session(state: FSMContext) -> None:
    active = await state.get_state()
    if active in (
        AdminManageState.waiting_public_package_prices.state,
        AdminManageState.confirming_public_package_prices.state,
    ):
        await state.set_state(None)
        await state.update_data({_SESSION: None})


async def handle_callback(cb: CallbackQuery, state: FSMContext, data: str) -> None:
    if data == f"{PREFIX}:history":
        await safe_answer_callback(cb)
        await clear_price_session(state)
        entries = await asyncio.to_thread(recent_price_changes)
        await safe_edit_admin(
            cb, state, "История цен пакетов (UTC)\n\n" + ("\n".join(entries) or "Изменений пока нет."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_back()]),
        )
        return

    if data == PREFIX:
        await safe_answer_callback(cb)
        await clear_price_session(state)
        if telegram_stars_pricing_mode() != "explicit":
            await safe_edit_admin(
                cb, state, "Цены Stars сейчас рассчитываются из рублей. Редактор доступен в режиме отдельных цен.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="⬅️ Тарифы", callback_data=ADMIN_TARIFFS)
                ]]),
            )
            return
        prices = await asyncio.to_thread(price_snapshot)
        rows = []
        for package in public_practice_packages():
            price = current_price(package.package_id, prices=prices)
            rows.append([InlineKeyboardButton(
                text=f"{package.title}: {price.rub} ₽ / {price.xtr} Stars",
                callback_data=f"{PREFIX}:pick:{package.package_id}",
            )])
        rows.append([InlineKeyboardButton(text="🗂 История цен пакетов", callback_data=f"{PREFIX}:history")])
        rows.append([InlineKeyboardButton(text="⬅️ Тарифы", callback_data=ADMIN_TARIFFS)])
        await safe_edit_admin(cb, state, "Выберите публичный пакет. Архивные подписки не изменятся.",
                              reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return

    if telegram_stars_pricing_mode() != "explicit":
        await clear_price_session(state)
        await safe_answer_callback(cb, "Режим цен изменился. Откройте «Тарифы» заново.", show_alert=True)
        return

    if data.startswith(f"{PREFIX}:pick:"):
        package_id = data.removeprefix(f"{PREFIX}:pick:")
        try:
            price = await asyncio.to_thread(current_price, package_id)
        except ValueError:
            await safe_answer_callback(cb, "Пакет недоступен.", show_alert=True)
            return
        await safe_answer_callback(cb)
        await state.update_data({_SESSION: {"package_id": package_id, "old": [price.revision, price.rub, price.xtr]}})
        await state.set_state(AdminManageState.waiting_public_package_prices)
        await safe_edit_admin(
            cb, state, f"{package_by_id(package_id).title}\nСейчас: {price.rub} ₽ / {price.xtr} Stars.\n\n"
            f"Отправьте две целые цены через пробел: сначала рубли, затем Stars. Например: {price.rub} {price.xtr}.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_back()]),
        )
        return

    session = (await state.get_data()).get(_SESSION)
    if (
        await state.get_state() != AdminManageState.confirming_public_package_prices.state
        or not session
        or data != f"{PREFIX}:save:{session.get('nonce')}"
    ):
        await safe_answer_callback(cb, "Подтверждение устарело. Откройте редактор заново.", show_alert=True)
        return
    await safe_answer_callback(cb)
    try:
        changed = await asyncio.to_thread(
            change_price, session["package_id"], expected=PackagePrice(*session["old"]),
            rub=session["rub"], xtr=session["xtr"], changed_by=cb.from_user.id,
        )
    except ValueError:
        changed = False
    await clear_price_session(state)
    text = (
        f"Цена сохранена: {session['rub']} ₽ / {session['xtr']} Stars.\n"
        "Новые экраны покупки и новые материалы с подстановкой цены используют её.\n"
        "Ранее подготовленную рекламу проверьте в «Управление рекламой → Проверка цен в рекламе». "
        "Показы и старые макеты автоматически не менялись."
        if changed else "Цена не сохранена: данные уже изменились. Откройте редактор заново."
    )
    await safe_edit_admin(cb, state, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ Тарифы", callback_data=ADMIN_TARIFFS)
    ]]))


async def handle_text(msg: Message, state: FSMContext) -> None:
    session = (await state.get_data()).get(_SESSION)
    if not session:
        await clear_price_session(state)
        await msg.answer("Откройте редактор заново: Тарифы → Изменить стоимость пакетов.")
        return
    match = _INPUT.fullmatch((msg.text or "").strip())
    rub, xtr = map(int, match.groups()) if match else (0, 0)
    if not (1 <= rub <= 1_000_000 and 1 <= xtr <= 100_000):
        await msg.answer("Введите две целые цены: от 1 до 1 000 000 ₽ и от 1 до 100 000 Stars.")
        return
    _, old_rub, old_xtr = session["old"]
    if (rub, xtr) == (old_rub, old_xtr):
        await msg.answer("Обе цены остались прежними. Введите новые цены или нажмите «Отмена».")
        return
    nonce = uuid4().hex[:16]
    await state.update_data({_SESSION: {**session, "rub": rub, "xtr": xtr, "nonce": nonce}})
    await state.set_state(AdminManageState.confirming_public_package_prices)
    title = package_by_id(session["package_id"]).title
    await msg.answer(
        f"{title}\nБыло: {old_rub} ₽ / {old_xtr} Stars.\nБудет: {rub} ₽ / {xtr} Stars.\n\n"
        "Уже опубликованные объявления и картинки не изменятся. Сохранить?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Сохранить цены", callback_data=f"{PREFIX}:save:{nonce}")], _back()
        ]),
    )
