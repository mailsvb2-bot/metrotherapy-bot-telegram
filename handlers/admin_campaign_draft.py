"""Private Telegram form for the existing advertising request gateway."""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from html import escape
from secrets import token_hex
from time import time
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit
from handlers.admin_inline_states import AdminManageState
from services.ai_copywriter import suggest_direct_ads
from services.growth_apply_gateway import create_campaign_change, require_campaign_operator
from services.growth_yandex_campaigns import direct_network_drafts_enabled, placement_payload

PREFIX = "admin:growth:autopilot:draft"
BACK = "admin:growth:autopilot:campaigns"
_KEY = "admin_campaign_draft"
_ACTION = "campaign_create"


def _private(message: Message | None) -> bool:
    return getattr(getattr(message, "chat", None), "type", None) == "private"


def _button(text: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{PREFIX}:{action}")


def _menu(token: str, *rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [_button("Отмена", f"cancel:{token}")]])


async def _close(state: FSMContext) -> None:
    await state.update_data({_KEY: None})
    await state.set_state(None)


async def _prompt(message: Message, state: FSMContext, flow: dict, step: str, text: str) -> None:
    sent = await message.answer(text, reply_markup=ForceReply())
    await state.update_data({_KEY: {**flow, "step": step, "reply_to": sent.message_id}})


async def _active(state: FSMContext) -> dict:
    if await state.get_state() != AdminManageState.waiting_campaign_draft.state:
        return {}
    flow = (await state.get_data()).get(_KEY)
    return flow if isinstance(flow, dict) and flow.get("expires", 0) > time() else {}


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    message = cb.message
    if message is None or isinstance(message, InaccessibleMessage) or not _private(message):
        await safe_answer_callback(cb, "Создать заявку можно только в личном чате с ботом.", show_alert=True)
        return True
    try:
        await asyncio.to_thread(require_campaign_operator, ctx.uid, _ACTION)
    except PermissionError as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
        return True
    action, _, token = (cb.data or "").removeprefix(PREFIX + ":").partition(":")
    if action == "start" and not token:
        current = await state.get_state()
        if current not in {None, AdminManageState.waiting_campaign_draft.state}:
            await safe_answer_callback(cb, "Сначала завершите другой ввод.", show_alert=True)
            return True
        token = token_hex(8)
        await state.set_state(AdminManageState.waiting_campaign_draft)
        flow: dict[str, Any] = {"token": token, "expires": time() + 600}
        if direct_network_drafts_enabled():
            await state.update_data({_KEY: {**flow, "step": "placement"}})
            await safe_edit(cb, "Где размещать новый выключенный черновик?", reply_markup=_menu(token,
                [_button("Поиск · ручные ставки", f"search:{token}")],
                [_button("РСЯ · видео и изображения", f"network:{token}")]))
            return True
        await safe_edit(cb, "Новый выключенный черновик Директа",
                        reply_markup=_menu(token, [_button("ИИ: идеи кампаний", f"ideas:{token}")]))
        await _prompt(message, state, flow, "name", "Ответьте на это сообщение названием кампании.")
        return True
    flow = await _active(state)
    if not flow or token != flow.get("token"):
        await safe_answer_callback(cb, "Этот черновик устарел. Откройте новую форму.", show_alert=True)
        return True
    if action == "cancel":
        await _close(state)
        await safe_edit(cb, "Форма закрыта. Заявка не создана.")
        return True
    if action in {"search", "network"} and flow["step"] == "placement":
        if action == "network" and not direct_network_drafts_enabled():
            await safe_answer_callback(cb, "Черновики РСЯ отключены.", show_alert=True)
            return True
        flow = {**flow, **({"placement": "network"} if action == "network" else {})}
        name = "РСЯ · оптимизация кликов, только сети" if action == "network" else "Поиск · ручное управление ставками"
        await safe_edit(cb, f"Новый выключенный черновик: {name}",
                        reply_markup=_menu(token, [_button("ИИ: идеи кампаний", f"ideas:{token}")]))
        await _prompt(message, state, flow, "name", "Ответьте на это сообщение названием кампании.")
        return True
    if action == "ideas" and flow["step"] == "name":
        if flow.get("ideas_loading") or flow.get("ideas"):
            await safe_answer_callback(cb, "Идеи уже запрошены.")
            return True
        await state.update_data({_KEY: {**flow, "ideas_loading": True}})
        await safe_answer_callback(cb, "Подбираю идеи. Можно продолжить вручную.")
        ideas = await asyncio.to_thread(suggest_direct_ads)
        active = await _active(state)
        if active.get("token") != token or active.get("step") != "name":
            return True
        await state.update_data({_KEY: {**active, "ideas_loading": False}})
        try:
            await asyncio.to_thread(require_campaign_operator, ctx.uid, _ACTION)
        except PermissionError as exc:
            await safe_edit(cb, escape(str(exc)))
            return True
        active = await _active(state)
        if active.get("token") != token or active.get("step") != "name":
            return True
        if not ideas:
            await safe_edit(cb, "ИИ не вернул подходящих идей. Можно ввести название вручную.",
                            reply_markup=_menu(token, [_button("Повторить запрос", f"ideas:{token}")]))
            return True
        await state.update_data({_KEY: {**active, "ideas": ideas}})
        preview = "\n\n".join(
            f"{i}. {escape(idea['name'])}\n{escape(idea['angle'])}\n"
            f"Пример: {escape(idea['title'])} · {escape(idea['text'])}"
            for i, idea in enumerate(ideas, 1)
        )
        await safe_edit(cb, "Идеи ИИ, не прогноз результатов. Выбор сохраняет название, идею и пример для подготовки объявления.\n\n" + preview,
                        reply_markup=_menu(token, [
                            _button(f"Взять идею {i + 1}", f"idea{i}:{token}") for i in range(len(ideas))
                        ]))
        return True
    if action in {"idea0", "idea1"} and flow["step"] == "name":
        selected_ideas = flow.get("ideas") or []
        index = int(action[-1])
        if index >= len(selected_ideas):
            await safe_answer_callback(cb, "Сначала получите идеи.", show_alert=True)
            return True
        await safe_edit(cb, f"Идея: {escape(selected_ideas[index]['name'])}\nДальше укажите свой бюджет.",
                        reply_markup=_menu(token))
        await _prompt(message, state, {**flow, "name": selected_ideas[index]["name"], "draft_idea": selected_ideas[index]}, "budget",
                      "Ответьте недельным бюджетом в рублях, например 500,50.")
        return True
    if action in {"today", "tomorrow"} and flow["step"] == "date":
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        start = (today + timedelta(days=int(action == "tomorrow"))).isoformat()
        await state.update_data({_KEY: {**flow, "step": "confirm", "date": start}})
        rubles, kopecks = divmod(flow["weekly_minor"], 100)
        await safe_edit(
            cb,
            f"Черновик: {escape(flow['name'])}\nДата начала: {start}\n"
            f"Недельный бюджет: {rubles}.{kopecks:02d} ₽\n"
            + (f"РСЯ, только сети. Максимум за клик: {flow['bid_ceiling_minor'] // 100}.{flow['bid_ceiling_minor'] % 100:02d} ₽.\n"
               if flow.get("placement") == "network" else "Поиск · ручные ставки.\n")
            + "\nЭто заявка на выключенный черновик. Для исполнения нужно отдельное согласование и подтверждение.",
            reply_markup=_menu(token, [_button("Подать заявку", f"submit:{token}")],
                               [_button("Изменить бюджет", f"editbudget:{token}")]),
        )
        return True
    if action == "editbudget" and flow["step"] == "confirm":
        await safe_edit(cb, "Укажите новый недельный бюджет.", reply_markup=_menu(token))
        await _prompt(message, state, flow, "budget", "Ответьте новой суммой в рублях, например 500,50.")
        return True
    if action != "submit" or flow["step"] != "confirm":
        await safe_answer_callback(cb, "Сначала заполните все шаги формы.", show_alert=True)
        return True
    from services.growth_apply_gateway import GrowthApplyGatewayUnavailable
    from services.growth_yandex_campaigns import CampaignUnconfirmed

    try:
        row = await asyncio.to_thread(
            create_campaign_change, action=_ACTION, campaign_id=0, actor=ctx.uid,
            submission_id=f"ui-draft:{token}", start_date=flow["date"],
            weekly_budget_minor=flow["weekly_minor"], draft_name=flow["name"], draft_idea=flow.get("draft_idea"),
            **placement_payload(flow),
        )
    except (ValueError, CampaignUnconfirmed, PermissionError) as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
        return True
    except GrowthApplyGatewayUnavailable:
        await safe_answer_callback(cb, "Не удалось записать заявку. Проверьте список перед повтором.", show_alert=True)
        return True
    if (await _active(state)).get("token") == token:
        await _close(state)
    await safe_edit(
        cb, f"Заявка #{row['id']} передана на согласование. В Директ ничего не отправлено.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="К заявкам", callback_data="admin:growth:autopilot:apply:today"),
            InlineKeyboardButton(text="Управление рекламой", callback_data=BACK),
        ]]),
    )
    return True


async def handle_text(message: Message, state: FSMContext) -> None:
    flow = await _active(state)
    if not _private(message) or not flow or not message.from_user:
        return
    if getattr(message.reply_to_message, "message_id", None) != flow.get("reply_to"):
        return
    if not message.text:
        return
    try:
        await asyncio.to_thread(require_campaign_operator, message.from_user.id, _ACTION)
    except PermissionError as exc:
        await _close(state)
        await message.answer(str(exc))
        return
    text = (message.text or "").strip()
    if flow["step"] == "name":
        name = " ".join(text.split())
        if not 1 <= len(name) <= 120 or name.startswith("/"):
            await _prompt(message, state, flow, "name", "Название должно быть от 1 до 120 символов. Ответьте названием.")
            return
        await _prompt(message, state, {**flow, "name": name}, "budget",
                      "Ответьте недельным бюджетом в рублях, например 500 или 500,50.")
    elif flow["step"] in {"budget", "ceiling"}:
        parts = re.fullmatch(r"(\d{1,10})(?:[,.](\d{1,2}))?", text, flags=re.ASCII)
        minor = (int(parts[1]) * 100 + int((parts[2] or "").ljust(2, "0"))) if parts else 0
        if minor <= 0 or (flow["step"] == "ceiling" and minor > flow["weekly_minor"]):
            await _prompt(message, state, flow, flow["step"], "Нужна положительная сумма в рублях, не выше недельного бюджета для лимита клика.")
            return
        if flow["step"] == "budget":
            flow = {**flow, "weekly_minor": minor}
            if flow.get("placement") == "network":
                await _prompt(message, state, flow, "ceiling", "Ответьте максимальной ценой одного клика в РСЯ в рублях, например 25,50.")
                return
        else:
            flow = {**flow, "bid_ceiling_minor": minor}
        token = flow["token"]
        await state.update_data({_KEY: {**flow, "step": "date", "reply_to": None}})
        await message.answer("Выберите дату начала, МСК:", reply_markup=_menu(token, [
            _button("Сегодня", f"today:{token}"), _button("Завтра", f"tomorrow:{token}"),
        ]))
