"""Private Telegram moderation review. It can only create requests, not publish ads."""
from __future__ import annotations

import asyncio
from html import escape
from secrets import token_hex
from time import time
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit
from services.growth_apply_gateway import (
    GrowthApplyGatewayUnavailable,
    create_campaign_change,
    list_moderation_campaigns,
    preview_moderation_candidate,
    require_campaign_operator,
)
from services.growth_yandex_campaigns import CampaignUnconfirmed, bounded_int, targeting_summary

PREFIX = "admin:growth:autopilot:launch"
_BACK = "admin:growth:autopilot:campaigns"
_KEY = "admin_campaign_moderation_preview"


def _launch_button(title: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=title, callback_data=f"{PREFIX}:{suffix}")


def _markup(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows, [InlineKeyboardButton(text="К управлению рекламой", callback_data=_BACK)],
    ])


def _rubles(minor: int) -> str:
    whole, fractional = divmod(minor, 100)
    return f"{whole}.{fractional:02d} ₽"


def _format_candidate(candidate: dict[str, Any]) -> str:
    snapshot = candidate["snapshot"]
    name = escape(candidate["campaign_name"]) or "Без названия"
    image = snapshot["image_hash"]
    return "\n".join((
        f"Заявка на модерацию: {name} · #{candidate['campaign_id']}",
        f"Объявление #{candidate['ad_id']}",
        f"Заголовок: {escape(snapshot['ad_title'])}",
        f"Текст: {escape(snapshot['ad_text'])}",
        f"Ссылка: {escape(snapshot['landing_url'])}",
        f"Регион: #{snapshot['region_id']} · Фраза: {escape(snapshot['keyword'])}",
        escape(targeting_summary(snapshot)),
        f"{'РСЯ · максимум за клик' if snapshot.get('placement') == 'network' else 'Ставка'}: {_rubles(snapshot['bid_minor'])} · Недельный бюджет: {_rubles(candidate['weekly_budget_minor'])}",
        f"Изображение: {escape(image) if image != 'none' else 'не прикреплено'}",
        f"Видеорасширение: #{snapshot['video_creative_id']}" if "video_creative_id" in snapshot else "Видео: не прикреплено",
        "",
        "Кнопка ниже только создаёт заявку. После отдельного согласования и исполнения "
        "Директ может начать показы, если объявление пройдёт модерацию.",
    ))


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    if getattr(getattr(getattr(cb, "message", None), "chat", None), "type", None) != "private":
        await safe_answer_callback(cb, "Рекламные заявки доступны только в личном чате с ботом.", show_alert=True)
        return True

    action, _, value = (cb.data or "").removeprefix(PREFIX + ":").partition(":")
    try:
        # Recheck action access even for cancelled or stale buttons.
        await asyncio.to_thread(require_campaign_operator, ctx.uid, "campaign_launch")
        if action == "list" and value.isascii() and value.isdigit():
            offset = int(value)
            await state.update_data({_KEY: None})
            campaigns, more = await asyncio.to_thread(list_moderation_campaigns, actor=ctx.uid, offset=offset)
            rows = [[_launch_button(f"{name or 'Без названия'} · #{cid}", f"pick:{cid}")] for cid, name in campaigns]
            pages = []
            if offset:
                pages.append(_launch_button("← Назад", f"list:{offset - 8}"))
            if more:
                pages.append(_launch_button("Далее →", f"list:{offset + 8}"))
            if pages:
                rows.append(pages)
            label = "Выберите кампанию с готовым черновиком." if campaigns else "На этой странице нет доступных кампаний."
            await safe_edit(cb, label, reply_markup=_markup(rows))
        elif action == "pick":
            await state.update_data({_KEY: None})
            candidate = await asyncio.to_thread(preview_moderation_candidate, actor=ctx.uid, campaign_id=bounded_int(value))
            token = token_hex(8)
            await state.update_data({_KEY: {"token": token, "expires": time() + 300, "candidate": candidate}})
            await safe_edit(cb, _format_candidate(candidate), reply_markup=_markup([
                [_launch_button("Подать заявку", f"send:{token}")],
                [_launch_button("Выбрать другую кампанию", "list:0")],
                [_launch_button("Отмена", f"cancel:{token}")],
            ]))
        elif action in {"send", "cancel"}:
            flow = (await state.get_data()).get(_KEY)
            if not isinstance(flow, dict) or flow["token"] != value or flow["expires"] <= time():
                raise ValueError("Эта проверка устарела. Снова выберите кампанию.")
            if action == "cancel":
                await state.update_data({_KEY: None})
                await safe_edit(cb, "Проверка отменена. Заявка не создана.", reply_markup=_markup([]))
                return True
            candidate = flow["candidate"]
            cap = candidate["weekly_budget_minor"]
            row = await asyncio.to_thread(
                create_campaign_change, action="campaign_launch", campaign_id=candidate["campaign_id"], actor=ctx.uid,
                previous_weekly_minor=cap, weekly_budget_minor=cap, ad_id=candidate["ad_id"],
                submission_id=f"ui-moderation:{value}", reviewed_moderation=candidate,
            )
            if (await state.get_data()).get(_KEY) == flow:
                await state.update_data({_KEY: None})
            await safe_edit(cb, f"Заявка #{row['id']} передана на согласование. На модерацию ничего не отправлено.",
                            reply_markup=_markup([[
                                InlineKeyboardButton(text="К заявкам", callback_data="admin:growth:autopilot:apply:today")
                            ]]))
        else:
            raise ValueError("Снова откройте управление рекламой.")
    except (ValueError, PermissionError, CampaignUnconfirmed) as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
    except GrowthApplyGatewayUnavailable:
        await safe_answer_callback(cb, "Не удалось записать заявку. Проверьте список.", show_alert=True)
    return True
