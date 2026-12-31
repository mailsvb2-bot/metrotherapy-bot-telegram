import asyncio
import logging
from aiogram.exceptions import TelegramAPIError

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from handlers.admin_visual_creatives import router as visual_creatives_router
from services.admin import is_platform_admin, is_staff
from services.db import db

router = Router()
router.include_router(visual_creatives_router)


def _message_user_id(message: Message) -> int | None:
    user = message.from_user
    return user.id if user is not None else None


def _active_funding_telegram_actor(message: Message, uid: int) -> bool:
    from sqlite3 import Error as DatabaseError
    from services.accounts.identity import AccountIdentitySnapshotUnavailable, read_account_identity_binding

    if (getattr(message.from_user, "is_bot", None) is not False
            or message.chat.type != "private" or message.chat.id != uid or uid <= 0):
        return False
    try:
        binding = read_account_identity_binding("telegram", str(uid))
        # Funding staff principals already use the original Telegram account
        # ID (also required by the VK/MAX staff bridge). Never fall back to a
        # detached or conflicting numeric role.
        return binding.account_id == uid and binding.status == "active" and is_platform_admin(uid)
    except AccountIdentitySnapshotUnavailable:
        return False  # no authoritative identity snapshot
    except (DatabaseError, OSError, ValueError):
        return False  # unavailable or malformed identity/admin read


def _users_count() -> int:
    with db() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


@router.message(Command("admin"))
async def admin_cmd(message: Message):
    uid = _message_user_id(message)
    if uid is None or not is_staff(uid):
        try:
            await message.answer("Недоступно.")
        except TelegramAPIError:
            logging.getLogger(__name__).exception("admin: failed to send deny message")
        return

    from handlers.admin_inline import _load_admin_ctx

    ctx = await asyncio.to_thread(_load_admin_ctx, int(uid))
    if ctx is None:
        await message.answer("Недоступно.")
        return

    await message.answer(
        "🛠 Админ-панель\n\nВыберите доступный раздел:",
        reply_markup=ctx.staff_kb,
    )


@router.message(Command("users"))
async def users(message: Message):
    uid = _message_user_id(message)
    if not is_platform_admin(uid):
        return
    count = await asyncio.to_thread(_users_count)
    await message.answer(f"👤 Пользователей: {count}")


@router.message(Command("adfunding"))
async def ad_funding_cmd(message: Message) -> None:
    """The same private funding intent owner as VK/MAX."""
    from services.admin_growth_funding_intent import execute_intent, is_intent_command, is_owner_funding_read, funding_autopilot_period, funding_direct_review_parameters, funding_conversion_hub_period, funding_creative_review_parameters, funding_experiment_parameters, funding_experiment_action_parameters, funding_experiment_catalog_cursor, funding_funnel_period
    from services.admin_growth_funding_ui import read_funding_view, format_funding_view
    from services.growth_funding_requests import FundingRequestBlocked

    uid = _message_user_id(message)
    if uid is None or message.chat.type != "private":
        return
    text = message.text or ""
    owner_funding_read = is_owner_funding_read(text)
    if owner_funding_read and not await asyncio.to_thread(_active_funding_telegram_actor, message, uid):
        return
    funnel_period = funding_funnel_period(text)
    if funnel_period:
        if message.chat.id != uid:
            return
        from services.funnel_analytics import build_owner_funnel_report
        from core.telegram_text import telegram_report_pages
        from sqlite3 import Error as DatabaseError

        try:
            result = await asyncio.to_thread(build_owner_funnel_report, funnel_period, staff_id=uid)
        except PermissionError:
            result = "Нет права на отчёт конверсии."
        except (ValueError, OSError, DatabaseError):
            result = "Доказательства воронки недоступны. Это не ноль переходов."
        for page in telegram_report_pages(result):
            await message.answer(page)
        return
    if not await asyncio.to_thread(is_platform_admin, uid):
        return
    autopilot_period = funding_autopilot_period(text)
    direct_review = funding_direct_review_parameters(text)
    creative_review = funding_creative_review_parameters(text)
    experiment_review = funding_experiment_parameters(text)
    experiment_action = funding_experiment_action_parameters(text)
    experiment_catalog = funding_experiment_catalog_cursor(text)
    studio_read = experiment_catalog is not None or bool(experiment_review) or bool(experiment_action)
    if studio_read and not await asyncio.to_thread(_active_funding_telegram_actor, message, uid):
        return
    hub_period = funding_conversion_hub_period(text)
    if hub_period:
        from services.growth_conversion_runtime_report import build_owner_conversion_hub_report
        try:
            result = await asyncio.to_thread(build_owner_conversion_hub_report, hub_period, staff_id=uid)
        except (ValueError, PermissionError, OSError):
            result = "Данные недоступны, никаких изменений."
    elif experiment_catalog is not None:
        from sqlite3 import Error as DatabaseError
        from services.growth_conversion_runtime_report import build_studio_experiment_catalog
        try:
            result, _ = await asyncio.to_thread(build_studio_experiment_catalog, staff_id=uid, before=experiment_catalog)
        except (ValueError, PermissionError):
            result = "Данные недоступны, никаких изменений."
        except (DatabaseError, OSError):
            result = "Данные недоступны, никаких изменений."
    elif experiment_action:
        from services.growth_conversion_runtime_report import build_studio_experiment_report
        try:
            parameters, card_id = experiment_action
            result = await asyncio.to_thread(build_studio_experiment_report, staff_id=uid, parameters=parameters,
                                             action_view=True, card_id=card_id)
        except (ValueError, PermissionError, OSError):
            result = "Данные недоступны, никаких изменений."
    elif experiment_review:
        from services.growth_conversion_runtime_report import build_studio_experiment_report
        try:
            result = await asyncio.to_thread(build_studio_experiment_report, staff_id=uid, parameters=experiment_review)
        except (ValueError, PermissionError, OSError):
            result = "Данные недоступны, никаких изменений."
    elif creative_review:
        from services.growth_conversion_runtime_report import build_native_creative_review
        try:
            result = await asyncio.to_thread(build_native_creative_review, staff_id=uid, parameters=creative_review)
        except (ValueError, PermissionError, OSError):
            result = "Данные недоступны, никаких изменений."
    elif direct_review:
        from services.growth_conversion_runtime_report import build_native_direct_review
        try:
            result = await asyncio.to_thread(build_native_direct_review, staff_id=uid, parameters=direct_review)
        except (ValueError, PermissionError, OSError):
            result = "Данные недоступны, никаких изменений."
    elif is_intent_command(text):
        # Only an authenticated private sender/chat equality may bind a
        # notification recipient. Other funding requests retain their API.
        if text.split(maxsplit=2)[1] in {"notify", "budget-notify"}:
            recipient = str(uid) if message.chat.id == uid and message.message_id > 0 else ""
            result = await asyncio.to_thread(execute_intent, uid, "telegram", text, str(message.message_id), private_recipient=recipient)
        else:
            result = await asyncio.to_thread(execute_intent, uid, "telegram", text, str(message.message_id))
    elif autopilot_period or text in {"/adfunding", "/adfunding balance", "/adfunding forecast", "/adfunding vk"}:
        try:
            if autopilot_period:
                from services.growth_autopilot import build_owner_autopilot_report
                result = await asyncio.to_thread(build_owner_autopilot_report, uid, autopilot_period)
            else:
                snapshot = await asyncio.to_thread(read_funding_view, uid, probe_direct=text.endswith(" balance"), probe_forecast=text.endswith(" forecast"),probe_vk=text=="/adfunding vk")
                result = format_funding_view(snapshot)
        except PermissionError:
            result = "Нет права на это действие."
        except (FundingRequestBlocked, OSError, ValueError):
            result = "Данные недоступны, никаких изменений."
    else:
        return
    from core.telegram_text import telegram_report_pages
    for page in telegram_report_pages(result):
        if owner_funding_read:
            if not await asyncio.to_thread(_active_funding_telegram_actor, message, uid):
                return
            from services.growth_funding_requests import _actor as require_funding_owner
            try:
                await asyncio.to_thread(require_funding_owner, uid)
            except PermissionError:
                await message.answer("Нет права на это действие.")
                return
        if studio_read:
            if not await asyncio.to_thread(_active_funding_telegram_actor, message, uid):
                return
            from services.growth_conversion_runtime_report import authorize_studio_experiment
            try:
                await asyncio.to_thread(authorize_studio_experiment, uid)
            except PermissionError:
                await message.answer("Нет права на это действие.")
                return
        await message.answer(page)


@router.message(Command("adconnect"))
async def ad_connect_cmd(message: Message) -> None:
    from services.growth_provider_readiness import connection_probe, build_provider_readiness_snapshot, format_provider_readiness

    uid = _message_user_id(message)
    if uid is None or message.chat.type != "private" or not await asyncio.to_thread(is_platform_admin, uid):
        return
    probe = connection_probe(message.text or "")
    if probe is None:
        return
    try:
        snapshot = await asyncio.to_thread(build_provider_readiness_snapshot, uid, probe)
        result = format_provider_readiness(snapshot)
    except PermissionError:
        result = "Нет права на это действие."
    except (ValueError, OSError):
        result = "Данные недоступны, никаких изменений."
    from core.telegram_text import telegram_report_pages
    for page in telegram_report_pages(result + "\n\n/adconnect direct · /adconnect metrika · /adconnect vk · /adconnect vk report · /adconnect vk history"):
        await message.answer(page)


@router.message(Command("admaterials"))
async def ad_materials_cmd(message: Message) -> None:
    from services.admin_growth_materials import execute_materials_command
    from core.telegram_text import telegram_report_pages

    uid = _message_user_id(message)
    if uid is None or message.chat.type != "private" or message.chat.id != uid:
        return
    result = await asyncio.to_thread(execute_materials_command, uid, message.text or "")
    for page in telegram_report_pages(result):
        await message.answer(page)


@router.message(Command("adbudget"))
async def ad_safe_campaign_cmd(message: Message) -> None:
    """Same private exact reduction commands as linked VK/MAX staff."""
    from services.admin_growth_budget_ui import execute_safe_campaign_command, is_safe_campaign_command
    from core.telegram_text import telegram_report_pages

    uid = _message_user_id(message)
    text = message.text or ""
    if (uid is None or message.chat.type != "private" or message.chat.id != uid
            or not await asyncio.to_thread(is_platform_admin, uid)):
        return
    if not is_safe_campaign_command(text):
        await message.answer("Откройте общий бюджет в админ-панели. Для отдельной остановки: /adbudget campaign-preview pause ID.")
        return
    result = await asyncio.to_thread(execute_safe_campaign_command, uid, "telegram", text)
    for page in telegram_report_pages(result):
        await message.answer(page)


@router.message(Command("ad_request"))
async def ad_request_cmd(message: Message) -> None:
    """Create a review request through the existing guarded gateway."""
    from services.growth_apply_gateway import create_campaign_change
    from services.growth_yandex_campaigns import CampaignUnconfirmed, bounded_int

    uid = _message_user_id(message)
    if uid is None or message.chat.type != "private":
        return
    parts = (message.text or "").split()
    try:
        if len(parts) >= 5 and parts[1] == "draft":
            row = await asyncio.to_thread(
                create_campaign_change, action="campaign_create", campaign_id=0, actor=uid,
                submission_id=str(message.message_id), start_date=parts[2],
                weekly_budget_minor=bounded_int(parts[3]), draft_name=" ".join(parts[4:]),
            )
        elif len(parts) >= 2 and parts[1] == "prepare":
            command = (message.text or "").split(maxsplit=6)
            values = [value.strip() for value in command[-1].split("|")]
            if len(command) != 7 or len(values) != 3:
                raise ValueError("Формат: /ad_request prepare КАМПАНИЯ РЕГИОН БЮДЖЕТ СТАВКА ФРАЗА | ЗАГОЛОВОК | ТЕКСТ")
            keyword, title, text = values
            row = await asyncio.to_thread(
                create_campaign_change, action="ad_draft_prepare", campaign_id=bounded_int(command[2]), actor=uid,
                submission_id=str(message.message_id), weekly_budget_minor=bounded_int(command[4]),
                ad_draft={"region_id": command[3], "bid_minor": command[5], "keyword": keyword,
                          "title": title, "text": text},
            )
        elif len(parts) == 3 and parts[1] == "pause":
            row = await asyncio.to_thread(create_campaign_change, action="campaign_pause",
                                          campaign_id=bounded_int(parts[2]), actor=uid, submission_id=str(message.message_id))
        elif (len(parts) == 4 and parts[1] == "resume") or (len(parts) == 5 and parts[1] == "launch"):
            cap = bounded_int(parts[3])
            row = await asyncio.to_thread(
                create_campaign_change, action=f"campaign_{parts[1]}", campaign_id=bounded_int(parts[2]),
                actor=uid, submission_id=str(message.message_id), previous_weekly_minor=cap, weekly_budget_minor=cap,
                ad_id=bounded_int(parts[4]) if parts[1] == "launch" else 0,
            )
        elif len(parts) == 5 and parts[1] == "budget":
            row = await asyncio.to_thread(
                create_campaign_change, action="budget_change", campaign_id=bounded_int(parts[2]),
                actor=uid, submission_id=str(message.message_id), previous_weekly_minor=bounded_int(parts[3]), weekly_budget_minor=bounded_int(parts[4]),
            )
        else:
            await message.answer("Откройте «Управление рекламой» в панели: там формат команд и заявки.")
            return
    except PermissionError:
        await message.answer("Нет права на это рекламное действие.")
        return
    except (ValueError, CampaignUnconfirmed) as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"Заявка #{row['id']}. Статус: {row['status']}. Команда не выполняет действие в кабинете.")


@router.message(Command("ad_results"))
async def ad_results_cmd(message: Message) -> None:
    from services.growth_autopilot import build_provider_campaign_report
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, bounded_int

    uid = _message_user_id(message)
    if uid is None or message.chat.type != "private":
        return
    parts = (message.text or "").split()
    if len(parts) not in {2, 3} or (len(parts) == 3 and parts[2] not in {"1", "7", "30"}):
        await message.answer("Использование: /ad_results ID [1|7|30], по умолчанию 7 дней")
        return
    try:
        text = await asyncio.to_thread(build_provider_campaign_report,
                                       campaign_id=bounded_int(parts[1]), staff_id=uid,
                                       days=int(parts[2]) if len(parts) == 3 else 7)
    except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
        text = str(exc)
    await message.answer(text)
