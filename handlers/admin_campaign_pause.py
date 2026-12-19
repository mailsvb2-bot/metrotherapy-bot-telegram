"""Private campaign pause preview; all execution stays in Growth Apply."""
from __future__ import annotations

import asyncio
from html import escape
from secrets import token_hex
from time import time

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit
from services.growth_apply_gateway import (
    GrowthApplyGatewayUnavailable,
    create_campaign_change,
    list_pause_campaigns,
    preview_campaign_pause,
    require_campaign_operator,
)
from services.growth_yandex_campaigns import CampaignUnconfirmed, bounded_int

PREFIX = "admin:growth:autopilot:pause"
_KEY = "admin_campaign_pause_preview"
_BACK = "admin:growth:autopilot:campaigns"


def _button(text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{PREFIX}:{suffix}")


def _keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows, [InlineKeyboardButton(text="К управлению рекламой", callback_data=_BACK)],
    ])


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    if getattr(getattr(getattr(cb, "message", None), "chat", None), "type", None) != "private":
        await safe_answer_callback(cb, "Рекламные заявки доступны только в личном чате с ботом.", show_alert=True)
        return True

    action, _, value = (cb.data or "").removeprefix(PREFIX + ":").partition(":")
    try:
        if action == "list" and value.isascii() and value.isdigit():
            offset = int(value)
            choices, more = await asyncio.to_thread(list_pause_campaigns, actor=ctx.uid, offset=offset)
            await state.update_data({_KEY: None})
            rows = [[_button(f"{name or 'Без названия'} · #{cid}", f"pick:{cid}")] for cid, name in choices]
            nav = [_button("← Назад", f"list:{offset - 8}")] if offset else []
            if more:
                nav.append(_button("Далее →", f"list:{offset + 8}"))
            if nav:
                rows.append(nav)
            await safe_edit(cb, "Выберите кампанию, которую хотите остановить." if choices
                            else "На этой странице нет доступных кампаний.", reply_markup=_keyboard(rows))
        elif action == "pick":
            candidate = await asyncio.to_thread(preview_campaign_pause, actor=ctx.uid, campaign_id=bounded_int(value))
            token = token_hex(8)
            await state.update_data({_KEY: {"token": token, "expires": time() + 300, "candidate": candidate}})
            await safe_edit(
                cb, f"Остановка: {escape(candidate['name'] or 'Без названия')} · #{candidate['campaign_id']}\n"
                "Кнопка только создаёт заявку. Кампания не остановится без согласования и отдельного исполнения.",
                reply_markup=_keyboard([[_button("Подать заявку", f"send:{token}"), _button("Отмена", f"cancel:{token}")]]),
            )
        elif action in {"send", "cancel"}:
            await asyncio.to_thread(require_campaign_operator, ctx.uid, "campaign_pause")
            flow = (await state.get_data()).get(_KEY)
            if not isinstance(flow, dict) or flow["token"] != value or flow["expires"] <= time():
                raise ValueError("Эта проверка устарела. Снова выберите кампанию.")
            if action == "cancel":
                await state.update_data({_KEY: None})
                await safe_edit(cb, "Проверка отменена. Заявка не создана.", reply_markup=_keyboard([]))
                return True
            candidate = flow["candidate"]
            row = await asyncio.to_thread(
                create_campaign_change, action="campaign_pause", campaign_id=candidate["campaign_id"], actor=ctx.uid,
                submission_id=f"ui-pause:{value}", reviewed_pause=candidate,
            )
            if (await state.get_data()).get(_KEY) == flow:
                await state.update_data({_KEY: None})
            await safe_edit(
                cb, f"Заявка #{row['id']} передана на согласование. Показы не остановлены этой кнопкой.",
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
