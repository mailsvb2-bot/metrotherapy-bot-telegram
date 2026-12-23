from __future__ import annotations

import asyncio
import logging
import sqlite3

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from core.telegram_text import telegram_report_pages
from handlers.admin_inline_common import AdminCtx, safe_edit_report

from services.admin_permissions import admin_callback_allowed
from services.release_contract_report import format_runtime_contract_report
from services.release_control_report import format_release_control_report

router = Router()
_REPORT_ERRORS = (sqlite3.Error, RuntimeError, ValueError)


async def _answer(message: Message, text: str) -> None:
    try:
        await message.answer(text)
    except TelegramAPIError:
        logging.getLogger(__name__).exception("admin release: failed to send message")


def _format_release_report() -> str:
    return format_release_control_report(limit=25) + "\n\n" + format_runtime_contract_report()


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx, log) -> bool:
    try:
        text = await asyncio.to_thread(_format_release_report)
    except _REPORT_ERRORS:
        log.exception("admin release: report unavailable")
        text = "🛑 Release/control отчёт недоступен."
    await safe_edit_report(cb, text, reply_markup=ctx.staff_kb)
    return True


@router.message(Command("release", "release_gate"))
async def release_control_cmd(message: Message) -> None:
    from handlers.admin_inline import _admin_ctx_from_message

    ctx = await _admin_ctx_from_message(message)
    if ctx is None or not admin_callback_allowed(
        callback_data="admin:release:gate",
        roles=ctx.roles,
        is_superadmin=ctx.is_superadmin,
        allowed_perms=ctx.allowed_perms,
    ):
        await _answer(message, "Недоступно.")
        return
    try:
        report = await asyncio.to_thread(_format_release_report)
    except _REPORT_ERRORS:
        logging.getLogger(__name__).exception("admin release: report unavailable")
        await _answer(message, "🛑 Release/control отчёт недоступен.")
        return
    for page in telegram_report_pages(report):
        await _answer(message, page)
