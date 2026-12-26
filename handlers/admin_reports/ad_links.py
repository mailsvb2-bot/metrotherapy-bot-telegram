from __future__ import annotations

import asyncio

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from handlers.admin_inline_common import AdminCtx, safe_edit
from keyboards.inline import kb_admin_ad_link_campaigns, kb_admin_ad_link_destinations, kb_admin_ad_links
from services.admin_ad_links import (
    ad_link_sources,
    ad_links_report,
    available_ad_link_destinations,
    create_selected_ad_link,
    create_selected_direct_campaign_link,
    direct_link_campaign_choices,
    format_ad_links_report,
    format_created_ad_link,
)

async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx, log) -> bool:
    data = str(cb.data or "")
    if data.startswith("admin:adlinks:create:"):
        parts = data.split(":")
        if len(parts) >= 4 and parts[3] == "campaign":
            try:
                if len(parts) == 4 or (len(parts) == 6 and parts[4] == "p" and parts[5].isascii() and parts[5].isdigit()):
                    offset = int(parts[5]) if len(parts) == 6 else 0
                    rows, more = await asyncio.to_thread(direct_link_campaign_choices, actor_id=ctx.uid, offset=offset)
                    text = "Выберите подтверждённую управляемую кампанию Директа." if rows else "Подтверждённых управляемых кампаний нет. Чужие кампании не подключаются."
                    await safe_edit(cb, text, reply_markup=kb_admin_ad_link_campaigns(rows, offset, more))
                    return True
                if len(parts) not in (5, 6) or not parts[4].isascii() or not parts[4].isdigit() or len(parts[4]) > 18 or int(parts[4]) <= 0:
                    raise ValueError("Invalid campaign selection")
                cid = int(parts[4])
                if len(parts) == 5:
                    await safe_edit(cb, f"Кампания #{cid}: выберите прямой бот или страницу выбора. Сайт и внешняя публикация отдельно.",
                                    reply_markup=kb_admin_ad_link_destinations(f"campaign:{cid}", available_ad_link_destinations()))
                    return True
                item = await asyncio.to_thread(create_selected_direct_campaign_link, cid, parts[5], actor_id=ctx.uid)
            except (ValueError, PermissionError, RuntimeError):
                await safe_edit(cb, "❌ Кампания или назначение не подтверждены.", reply_markup=kb_admin_ad_links())
                return True
            await safe_edit(cb, format_created_ad_link(item), reply_markup=kb_admin_ad_links())
            return True
        source = parts[3] if len(parts) in (4, 5) else ""
        if source not in ad_link_sources():
            await safe_edit(cb, "❌ Не понял источник рекламы.", reply_markup=kb_admin_ad_links())
            return True
        choices = available_ad_link_destinations()
        if len(parts) == 4:
            text = f"Источник: {ad_link_sources()[source]}\nВыберите прямой переход в бот либо страницу выбора мессенджера. Внешний сайт подключается отдельно; разрешение рекламной площадки проверяется при запуске."
            if not choices:
                text += "\nНи один канал не настроен."
            await safe_edit(cb, text, reply_markup=kb_admin_ad_link_destinations(source, choices))
            return True
        try:
            item = await asyncio.to_thread(create_selected_ad_link, source, parts[4], actor_id=ctx.uid, callback_id=cb.id)
        except (ValueError, PermissionError, RuntimeError):
            await safe_edit(cb, "❌ Ссылка не подтверждена: проверьте назначение и права.", reply_markup=kb_admin_ad_links())
            return True
        await safe_edit(cb, format_created_ad_link(item), reply_markup=kb_admin_ad_links())
        return True

    report = await asyncio.to_thread(ad_links_report)
    await safe_edit(cb, format_ad_links_report(report), reply_markup=kb_admin_ad_links())
    return True
