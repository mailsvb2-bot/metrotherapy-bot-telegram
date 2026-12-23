"""Private campaign control previews, with a single Growth Apply write path."""
from __future__ import annotations

import asyncio
import re
from html import escape
from secrets import token_hex
from time import time
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit
from handlers.admin_inline_states import AdminManageState
from services.growth_apply_gateway import (
    GrowthApplyGatewayUnavailable,
    create_campaign_change,
    list_campaign_control_choices,
    preview_campaign_control,
    require_campaign_operator,
)
from services.growth_yandex_campaigns import CampaignUnconfirmed, bounded_int

_PREFIX = "admin:growth:autopilot:"
_KEY = "admin_campaign_control_preview"
_BACK = "admin:growth:autopilot:campaigns"
_STATE = AdminManageState.waiting_campaign_budget
_ACTION = {"pause": "campaign_pause", "resume": "campaign_resume", "budget": "budget_change"}
_LABEL = {"pause": "Остановка", "resume": "Возобновление", "budget": "Изменение недельного бюджета"}
_PROMPT = "Ответьте на это сообщение новой суммой в рублях, например 1250,50."


def _button(mode: str, text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{_PREFIX}{mode}:{suffix}")


def _keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows, [InlineKeyboardButton(text="К управлению рекламой", callback_data=_BACK)],
    ])


def _rubles(minor: int) -> str:
    whole, kopecks = divmod(minor, 100)
    return f"{whole}.{kopecks:02} ₽"


def _preview(flow: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    c, mode, token = flow["candidate"], flow["mode"], flow["token"]
    label = f"{_LABEL[mode]}: {escape(c['name'] or 'Без названия')} · #{c['campaign_id']}"
    if mode == "pause":
        effect = "Кнопка только создаёт заявку. Кампания не остановится без согласования и отдельного исполнения."
    elif mode == "resume":
        effect = (f"Недельный бюджет: {_rubles(c['weekly_budget_minor'])}.\n"
                  "После согласования и отдельного исполнения могут возобновиться платные показы.")
    else:
        effect = (f"{_rubles(c['weekly_budget_minor'])} → {_rubles(flow['desired'])} в неделю.\n"
                  "Кампания останется остановленной. Кнопка только создаёт заявку на изменение.")
    if c.get("placement") == "network":
        label += f"\nРСЯ, только сети · максимум за клик {_rubles(c['bid_ceiling_minor'])}"
    return f"{label}\n{effect}", _keyboard([[
        _button(mode, "Подать заявку", f"send:{token}"), _button(mode, "Отмена", f"cancel:{token}"),
    ]])


async def _close(state: FSMContext) -> None:
    await state.update_data({_KEY: None})
    if await state.get_state() == _STATE.state:
        await state.set_state(None)


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    if getattr(getattr(getattr(cb, "message", None), "chat", None), "type", None) != "private":
        await safe_answer_callback(cb, "Рекламные заявки доступны только в личном чате с ботом.", show_alert=True)
        return True

    mode, _, tail = (cb.data or "").removeprefix(_PREFIX).partition(":")
    action, _, value = tail.partition(":")
    try:
        if mode not in _ACTION:
            raise ValueError("Снова откройте управление рекламой.")
        if action == "list" and value.isascii() and value.isdigit():
            offset = int(value)
            choices, more = await asyncio.to_thread(list_campaign_control_choices, actor=ctx.uid,
                                                    action=_ACTION[mode], offset=offset)
            await _close(state)
            rows = [[_button(mode, f"{name or 'Без названия'} · #{cid}", f"pick:{cid}")] for cid, name in choices]
            nav = [_button(mode, "← Назад", f"list:{offset - 8}")] if offset else []
            if more:
                nav.append(_button(mode, "Далее →", f"list:{offset + 8}"))
            if nav:
                rows.append(nav)
            await safe_edit(cb, f"{_LABEL[mode]}: выберите кампанию." if choices
                            else "На этой странице нет доступных кампаний.", reply_markup=_keyboard(rows))
        elif action == "pick":
            candidate = await asyncio.to_thread(preview_campaign_control, actor=ctx.uid, action=_ACTION[mode],
                                                campaign_id=bounded_int(value))
            current = await state.get_state()
            if mode == "budget" and current not in {None, _STATE.state}:
                raise ValueError("Сначала завершите другую открытую форму.")
            await _close(state)
            token = token_hex(8)
            flow = {"token": token, "expires": time() + 300, "candidate": candidate, "mode": mode}
            if mode == "budget":
                await safe_edit(cb, f"Текущий недельный бюджет: {_rubles(candidate['weekly_budget_minor'])}.",
                                reply_markup=_keyboard([[_button(mode, "Отмена", f"cancel:{token}")]]))
                prompt = await cb.message.answer(_PROMPT, reply_markup=ForceReply())
                await state.set_state(_STATE)
                await state.update_data({_KEY: {**flow, "reply_to": prompt.message_id}})
            else:
                await state.update_data({_KEY: flow})
                text, keyboard = _preview(flow)
                await safe_edit(cb, text, reply_markup=keyboard)
        elif action in {"send", "cancel"}:
            await asyncio.to_thread(require_campaign_operator, ctx.uid, _ACTION[mode])
            flow = (await state.get_data()).get(_KEY)
            if not isinstance(flow, dict) or flow["mode"] != mode or flow["token"] != value or flow["expires"] <= time():
                raise ValueError("Эта проверка устарела. Снова выберите кампанию.")
            if action == "cancel":
                await _close(state)
                await safe_edit(cb, "Проверка отменена. Заявка не создана.", reply_markup=_keyboard([]))
                return True
            if mode == "budget" and "desired" not in flow:
                raise ValueError("Сначала укажите новый недельный бюджет.")
            candidate = flow["candidate"]
            old = candidate.get("weekly_budget_minor", 0)
            row = await asyncio.to_thread(
                create_campaign_change, action=_ACTION[mode], campaign_id=candidate["campaign_id"], actor=ctx.uid,
                submission_id=f"ui-{mode}:{value}", reviewed_control=candidate,
                previous_weekly_minor=old, weekly_budget_minor=flow.get("desired", old),
            )
            if (await state.get_data()).get(_KEY) == flow:
                await _close(state)
            await safe_edit(
                cb, f"Заявка #{row['id']} передана на согласование. Показы и бюджет не менялись.",
                reply_markup=_keyboard([[
                    InlineKeyboardButton(text="К заявкам", callback_data="admin:growth:autopilot:apply:today"),
                ]]),
            )
        else:
            raise ValueError("Снова откройте управление рекламой.")
    except (ValueError, PermissionError, CampaignUnconfirmed) as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
    except GrowthApplyGatewayUnavailable:
        await safe_answer_callback(cb, "Не удалось записать заявку. Проверьте список.", show_alert=True)
    return True


async def handle_budget_text(message: Message, state: FSMContext) -> None:
    flow = (await state.get_data()).get(_KEY)
    if (getattr(message.chat, "type", None) != "private" or not message.from_user or not message.text
            or not isinstance(flow, dict) or flow.get("mode") != "budget" or not flow.get("reply_to")
            or getattr(message.reply_to_message, "message_id", None) != flow["reply_to"]):
        return
    if flow["expires"] <= time():
        await _close(state)
        await message.answer("Эта проверка устарела. Снова выберите кампанию.")
        return
    try:
        await asyncio.to_thread(require_campaign_operator, message.from_user.id, "budget_change")
        value = re.fullmatch(r"([0-9]{1,10})(?:[,.]([0-9]{1,2}))?", message.text.strip())
        if not value:
            raise ValueError("Введите сумму в рублях, например 1250,50.")
        desired = int(value[1])*100 + int((value[2] or "").ljust(2, "0"))
        if not 0 < desired <= 10**12 or desired == flow["candidate"]["weekly_budget_minor"]:
            raise ValueError("Новый бюджет должен быть больше нуля и отличаться от текущего.")
    except PermissionError as exc:
        await _close(state)
        await message.answer(str(exc))
        return
    except ValueError as exc:
        prompt = await message.answer(f"{exc} {_PROMPT}", reply_markup=ForceReply())
        await state.update_data({_KEY: {**flow, "reply_to": prompt.message_id}})
        return
    confirmed = {**flow, "desired": desired, "reply_to": None}
    await state.update_data({_KEY: confirmed})
    text, keyboard = _preview(confirmed)
    await message.answer(text, reply_markup=keyboard)
