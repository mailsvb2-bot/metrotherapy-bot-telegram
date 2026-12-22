"""Private choice of an existing video and one draft, without sending to Direct."""
from __future__ import annotations

import asyncio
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
    list_creative_attachment_campaigns,
    preview_video_attachment,
    require_campaign_operator,
    video_catalog,
)
from services.growth_yandex_campaigns import DIRECT_VIDEO_SEARCH_NOTE, CampaignUnconfirmed, bounded_int, normalized_video_id

_PREFIX = "admin:growth:autopilot:video:"
_BACK = "admin:growth:autopilot:campaigns"
_KEY = "admin_campaign_video_preview"
_STATE = AdminManageState.waiting_campaign_video


def _private(message: Message | None) -> bool:
    return getattr(getattr(message, "chat", None), "type", None) == "private"


def _button(text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=_PREFIX + suffix)


def _markup(rows: list[list[InlineKeyboardButton]], token: str | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows,
        [_button("Отмена", f"cancel:{token}")] if token else [
            InlineKeyboardButton(text="К управлению рекламой", callback_data=_BACK),
        ],
    ])


async def _end(state: FSMContext) -> None:
    await state.update_data({_KEY: None})
    if await state.get_state() == _STATE.state:
        await state.set_state(None)


async def _flow(state: FSMContext) -> dict[str, Any]:
    flow = (await state.get_data()).get(_KEY)
    return flow if isinstance(flow, dict) and flow["expires"] > time() and await state.get_state() == _STATE.state else {}


def _preview(flow: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    draft = flow["draft"]
    text = (f"Видео: {escape(flow['label'])}\n"
            f"Кампания: {escape(draft['campaign_name'] or 'Без названия')} · #{draft['campaign_id']}\n"
            f"Черновик объявления #{draft['ad_id']}.\n{DIRECT_VIDEO_SEARCH_NOTE}\n"
            "Кнопка только создаёт заявку. Прикрепление потребует согласования и отдельного исполнения.")
    return text, _markup([[_button("Подать заявку", f"send:{flow['token']}")]], flow["token"])


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    if not _private(cb.message):
        await safe_answer_callback(cb, "Рекламные заявки доступны только в личном чате с ботом.", show_alert=True)
        return True
    action, _, value = (cb.data or "").removeprefix(_PREFIX).partition(":")
    try:
        await asyncio.to_thread(require_campaign_operator, ctx.uid, "creative_attach")
        if await state.get_state() not in {None, _STATE.state}:
            raise ValueError("Сначала завершите другую открытую форму.")
        if action == "list" and value.isascii() and value.isdigit():
            offset = int(value)
            choices, more = await asyncio.to_thread(list_creative_attachment_campaigns, actor=ctx.uid, offset=offset)
            await _end(state)
            rows = [[_button(f"{name or 'Без названия'} · #{cid}", f"pick:{cid}")] for cid, name in choices]
            nav = [_button("← Назад", f"list:{offset - 8}")] if offset else []
            if more:
                nav.append(_button("Далее →", f"list:{offset + 8}"))
            if nav:
                rows.append(nav)
            await safe_edit(cb, "Выберите кампанию с одним черновиком объявления.", reply_markup=_markup(rows))
        elif action == "pick":
            draft = await asyncio.to_thread(preview_video_attachment, actor=ctx.uid, campaign_id=bounded_int(value))
            catalog = await asyncio.to_thread(video_catalog, actor=ctx.uid, campaign_id=draft["campaign_id"])
            token = token_hex(8)
            flow = {"token": token, "expires": time() + 300, "draft": draft, "catalog": catalog}
            await state.set_state(_STATE)
            await state.update_data({_KEY: flow})
            rows = [[_button(label, f"use:{i}:{token}")] for i, (_, label) in enumerate(catalog)]
            rows.append([_button("Ввести ID видео", f"id:{token}")])
            await safe_edit(cb, "Выберите готовое видео студии или кабинета из списка либо вставьте ID из Директа.",
                            reply_markup=_markup(rows, token))
        else:
            flow = await _flow(state)
            if not flow or value.rsplit(":", 1)[-1] != flow["token"]:
                raise ValueError("Эта проверка устарела. Снова выберите кампанию.")
            if action == "cancel":
                await _end(state)
                await safe_edit(cb, "Проверка отменена. Заявка не создана.", reply_markup=_markup([]))
            elif action == "id":
                prompt = await cb.message.answer("Ответьте только ID подготовленного видео Директа.", reply_markup=ForceReply())
                await state.update_data({_KEY: {**flow, "reply_to": prompt.message_id, "video_id": None}})
            elif action == "use":
                index, _, _ = value.partition(":")
                if not index.isascii() or not index.isdigit() or int(index) >= len(flow["catalog"]):
                    raise ValueError("Видео не найдено в списке.")
                video_id, label = flow["catalog"][int(index)]
                selected = {**flow, "video_id": video_id, "label": label, "reply_to": None, "from_catalog": True}
                await state.update_data({_KEY: selected})
                text, keyboard = _preview(selected)
                await safe_edit(cb, text, reply_markup=keyboard)
            elif action == "send" and flow.get("video_id"):
                if flow.get("from_catalog") and (flow["video_id"], flow["label"]) not in await asyncio.to_thread(
                    video_catalog, actor=ctx.uid, campaign_id=flow["draft"]["campaign_id"],
                ):
                    raise ValueError("Список видео изменился. Снова откройте форму.")
                draft = flow["draft"]
                row = await asyncio.to_thread(
                    create_campaign_change, action="creative_attach", actor=ctx.uid, campaign_id=draft["campaign_id"],
                    ad_id=draft["ad_id"], video_id=flow["video_id"], reviewed_video=draft,
                    submission_id=f"ui-video:{flow['token']}",
                )
                if (await state.get_data()).get(_KEY) == flow:
                    await _end(state)
                await safe_edit(cb, f"Заявка #{row['id']} передана на согласование. Объявление не менялось.",
                                reply_markup=_markup([[
                                    InlineKeyboardButton(text="К заявкам", callback_data="admin:growth:autopilot:apply:today"),
                                ]]))
            else:
                raise ValueError("Сначала выберите видео.")
    except (ValueError, PermissionError, CampaignUnconfirmed) as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
    except GrowthApplyGatewayUnavailable:
        await safe_answer_callback(cb, "Не удалось записать заявку. Проверьте список.", show_alert=True)
    return True


async def handle_text(message: Message, state: FSMContext) -> None:
    flow = await _flow(state)
    if (not _private(message) or not message.text or not message.from_user or not flow or not flow.get("reply_to")
            or getattr(message.reply_to_message, "message_id", None) != flow["reply_to"]):
        return
    try:
        await asyncio.to_thread(require_campaign_operator, message.from_user.id, "creative_attach")
        video_id = normalized_video_id(message.text.strip())
    except PermissionError as exc:
        await _end(state)
        await message.answer(str(exc))
        return
    except ValueError as exc:
        prompt = await message.answer(str(exc), reply_markup=ForceReply())
        await state.update_data({_KEY: {**flow, "reply_to": prompt.message_id}})
        return
    selected = {**flow, "video_id": video_id, "label": f"ID {video_id}", "reply_to": None, "from_catalog": False}
    await state.update_data({_KEY: selected})
    text, keyboard = _preview(selected)
    await message.answer(text, reply_markup=keyboard)
