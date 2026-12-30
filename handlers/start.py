import asyncio
import hashlib
import logging
import sqlite3
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from handlers.menu import send_main_menu
from keyboards.inline import kb_demo_kind, kb_main_async
from services.acquisition_attribution import unmeasured_start_meta
from services.growth_click_tracking import handle_direct_measurement_entry, is_local_measurement_payload, record_measured_start_safe
from services.events import log_event, log_runtime_event
from services.gift_claims import claim_gift_token, is_gift_token, normalize_gift_token
from services.messenger.entrypoints import register_user_entry
from services.messenger.release_probe import candidate_probe_response

router = Router()
log = logging.getLogger(__name__)

HELP_TEXT = (
    "❓ Помощь\n\n"
    "Главный путь: откройте /start, выберите демо и следуйте подсказкам.\n\n"
    "Не запускайте практику за рулём, при управлении транспортом или механизмами. "
    "Дождитесь безопасной остановки или слушайте как пассажир.\n\n"
    "Если во время практики становится хуже, остановите аудио. "
    "При остром или небезопасном состоянии обратитесь за живой профессиональной помощью.\n\n"
    "Если что-то зависло: отправьте /start ещё раз."
)

PRIVACY_TEXT = (
    "🔒 Конфиденциальность\n\n"
    "Бот хранит данные, необходимые для работы сервиса: прогресс практик, оценки состояния, "
    "ответы о телесных ощущениях, настройки и события доставки. Платёжные и возвратные записи "
    "сохраняются отдельно для исполнения покупок и обязательного учёта.\n\n"
    "Получить копию данных: /mydata\n"
    "Удалить поведенческую историю: /deletemydata\n"
    "Отключить локальный рекламный учёт: /measurementoff\n\n"
    "Не отправляйте в бот экстренные медицинские данные. При остром состоянии обращайтесь к специалисту."
)

SITE_TEXT = "🌐 Сайт проекта: https://metrotherapy.ru"

START_FALLBACK_TEXT = (
    "🌿 Добро пожаловать в Метротерапию.\n\n"
    "Выберите действие в меню ниже. Если Вы впервые здесь — начните с бесплатной практики."
)


def _message_user(message: Message) -> User | None:
    return message.from_user


def _user_id(message: Message) -> int | None:
    user = _message_user(message)
    return user.id if user is not None else None


def _private_entry(message: Message) -> bool:
    user = _message_user(message)
    chat = getattr(message, "chat", None)
    return (user is not None and getattr(user, "is_bot", None) is False
            and type(user.id) is int and user.id > 0
            and getattr(chat, "type", None) == "private"
            and getattr(chat, "id", None) == user.id)


def _payload_log_meta(payload: str | None) -> dict[str, object]:
    """Describe a start payload without exposing bearer tokens or raw campaign text."""
    raw = str(payload or "").strip()
    normalized = normalize_gift_token(raw)
    if is_gift_token(normalized):
        kind = "paid_gift"
    elif raw.startswith("gift_"):
        kind = "legacy_gift"
    elif raw.startswith("ad_"):
        kind = "ad_link"
    elif raw:
        kind = "attribution"
    else:
        kind = "empty"
    return {
        "payload_kind": kind,
        "payload_len": len(raw),
        "payload_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] if raw else "",
    }


def _log_safe(user_id: int | None, event: str, payload: dict | None = None) -> None:
    if user_id is None:
        return
    try:
        log_event(int(user_id), event, payload or {})
    except (sqlite3.Error, RuntimeError, OSError, TypeError, ValueError):
        log.debug("funnel event skipped", exc_info=True)


def _register_user_entry_safe(message: Message, payload: str) -> int | None:
    user = _message_user(message)
    if user is None:
        return
    user_id = user.id
    if not _private_entry(message) and (payload.startswith("ref_") or is_local_measurement_payload(payload)):
        payload = ""  # Public menu remains functional, but no referral or measurement authority.
    safe_extra = {"user_id": user_id, **_payload_log_meta(payload)}
    try:
        registered = register_user_entry(
            user_id,
            platform="telegram",
            external_user_id=str(user_id),
            username=user.username,
            display_name=user.full_name,
            first_name=user.first_name,
            start_payload=payload,
        )
        return int(registered.user_id) if registered is not None else None
    except ValueError:
        log.exception("Bad start payload", extra=safe_extra)
    except (sqlite3.Error, RuntimeError, OSError, TypeError, AttributeError):
        log.exception("Failed to register start entry", extra=safe_extra)
    return None


def _claim_gift_safe(message: Message, token: str) -> tuple[str, int | None]:
    from services.accounts import identity as account_identity

    user = _message_user(message)
    chat = getattr(message, "chat", None)
    if (user is None or getattr(user, "is_bot", None) is not False or type(user.id) is not int or user.id <= 0
            or getattr(chat, "type", None) != "private"
            or getattr(chat, "id", None) != user.id):
        return "Подарок можно активировать только из личного профиля пользователя.", None
    canonical_id = _register_user_entry_safe(message, token)
    if canonical_id is None or canonical_id <= 0:
        return "Не удалось подтвердить Ваш профиль. Откройте подарочную ссылку позже.", None
    try:
        binding = account_identity.read_account_identity_binding("telegram", str(user.id))
    except (sqlite3.Error, OSError, account_identity.AccountIdentitySnapshotUnavailable):
        return "Не удалось подтвердить Ваш профиль. Откройте подарочную ссылку позже.", None
    # An ordinary first-seen Telegram account may not need a bridge
    # verification. A different canonical account must be explicitly linked.
    if (binding.account_id != canonical_id or binding.status != "active"
            or (canonical_id != user.id and not binding.verified_at)):
        return "Не удалось подтвердить Ваш профиль. Откройте подарочную ссылку позже.", None
    result = claim_gift_token(gift_token=token, recipient_user_id=canonical_id, platform="telegram",
                              recipient_external_user_id=str(user.id))
    if result.status == "recipient_unverified":
        return result.message, None  # The transactional identity fence denied a stale snapshot.
    try:
        log_event(canonical_id, "gift_claim_attempt", {"status": result.status, "package_id": result.package_id})
    except (sqlite3.Error, RuntimeError, OSError, TypeError, ValueError):
        log.debug("gift claim event skipped", exc_info=True)
    return result.message, canonical_id


async def _open_main_menu_fail_open(message: Message, *, fallback_text: str = START_FALLBACK_TEXT) -> None:
    """Open the Telegram entry menu even if personalization/analytics are broken.

    /start is the public ingress of the bot. It must not be blocked by DB writes,
    personalization reads, funnel logging, or any other non-critical side effect.
    """
    try:
        await send_main_menu(message)
        return
    except (TelegramAPIError, sqlite3.Error, RuntimeError, OSError, TypeError, ValueError, AttributeError):
        log.exception(
            "Primary /start menu failed; sending minimal fail-open menu",
            extra={"user_id": _user_id(message)},
        )

    try:
        await message.answer(fallback_text, reply_markup=await kb_main_async(user_id=_user_id(message)))
    except TelegramAPIError:
        log.exception("Fallback /start answer failed", extra={"user_id": _user_id(message)})
        raise


async def _timed_start_stage(stage: str, operation):
    """Attribute slow /start steps without logging user IDs or payloads."""
    started = time.monotonic()
    try:
        return await operation
    finally:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        if elapsed_ms > 1500:
            log.warning("SLOW /start stage=%s duration_ms=%d", stage, elapsed_ms)


@router.message(CommandStart())
async def start_cmd(message: Message):
    payload = ""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        payload = parts[1].strip()

    if getattr(getattr(message, "chat", None), "type", None) == "private":
        proof = candidate_probe_response(payload, platform="telegram", external_user_id=_user_id(message))
        if proof is not None:
            await message.answer(proof)
            return

    token = normalize_gift_token(payload)
    if is_gift_token(token):
        text, account_id = await asyncio.to_thread(_claim_gift_safe, message, token)
        if account_id is None:
            await message.answer(text)
            return
        await message.answer(text, reply_markup=await kb_main_async(user_id=account_id))
        # The legacy main-menu helper accepts a raw Telegram Message. Do not
        # run it with a different linked canonical owner after a gift claim.
        if account_id == _user_id(message):
            await _open_main_menu_fail_open(message)
        return

    # Legacy short gift/referral payloads still need entry registration before special handling.
    if payload.startswith("gift_"):
        if not _private_entry(message):
            await message.answer("Подарок можно активировать только из личного профиля пользователя.")
            return
        account_id = await asyncio.to_thread(_register_user_entry_safe, message, payload)
        if not account_id:
            await message.answer("Не удалось подтвердить Ваш профиль. Откройте подарочную ссылку позже.")
            return
        code = payload.removeprefix("gift_").strip()
        safe_extra = {"user_id": _user_id(message), **_payload_log_meta(payload)}
        try:
            from handlers.gift_flow import send_gift_intro

            await send_gift_intro(message, code)
        except ImportError:
            log.exception("gift_flow import failed", extra=safe_extra)
            await message.answer("🎁 Вам подарили «Метротерапию». Откройте ссылку ещё раз.")
        except (sqlite3.Error, TelegramAPIError):
            log.exception("gift intro failed", extra=safe_extra)
            await message.answer("🎁 Вам подарили «Метротерапию». Откройте ссылку ещё раз.")
        except (ValueError, TypeError, AttributeError):
            log.exception("gift intro failed (unexpected)", extra=safe_extra)
            await message.answer("🎁 Вам подарили «Метротерапию». Откройте ссылку ещё раз.")
        if account_id == _user_id(message):
            await _open_main_menu_fail_open(message)
        return

    # Plain /start is a hot path: answer first, all side effects afterwards.
    # Distinguish outbound Telegram delay from optional registration/analytics
    # work; never put raw attribution tokens or user identifiers in perf logs.
    await _timed_start_stage("menu", _open_main_menu_fail_open(message))
    canonical_user_id = await _timed_start_stage(
        "entry_registration",
        asyncio.to_thread(_register_user_entry_safe, message, payload),
    )
    # Only the confirmed private human sender's resolved account can close
    # or open a measurement interval. Keep the menu functional without it.
    if not canonical_user_id or not _private_entry(message):
        return
    direct_reply = await asyncio.to_thread(handle_direct_measurement_entry, canonical_user_id, platform="telegram", payload=payload)
    if direct_reply is not None:
        if direct_reply:
            await message.answer(direct_reply)
        return
    if payload.casefold().startswith("acq_"):
        await _timed_start_stage("funnel_log", asyncio.to_thread(
            record_measured_start_safe, canonical_user_id, platform="telegram", payload=payload))
    else:
        await _timed_start_stage(
            "funnel_log",
            asyncio.to_thread(log_runtime_event, canonical_user_id, event_type="funnel_start_command",
                              payload=unmeasured_start_meta(payload, platform="telegram"), source="telegram"),
        )


@router.message(lambda message: is_gift_token(normalize_gift_token(getattr(message, "text", ""))))
async def claim_gift_text(message: Message):
    token = normalize_gift_token(message.text or "")
    text, account_id = await asyncio.to_thread(_claim_gift_safe, message, token)
    if account_id is None:
        await message.answer(text)
        return
    await message.answer(text, reply_markup=await kb_main_async(user_id=account_id))


@router.message(F.text.casefold().in_({"start", "/start", "старт", "начать", "начать заново", "меню", "menu"}))
async def safe_start_text_fallback(message: Message):
    await _open_main_menu_fail_open(message, fallback_text="🌿 Главное меню Метротерапии.\n\nВыберите действие:")


@router.message(Command("programs"))
async def programs_cmd(message: Message):
    await asyncio.to_thread(_log_safe, _user_id(message), "funnel_programs_command", {})
    await message.answer(
        "🎧 Выберите бесплатную практику. После неё можно будет открыть полный маршрут.",
        reply_markup=kb_demo_kind(),
    )


@router.message(Command("tariffs"))
async def tariffs_cmd(message: Message):
    await asyncio.to_thread(_log_safe, _user_id(message), "funnel_tariffs_command", {})
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 Открыть пакеты практик", callback_data="sub:menu")],
            [InlineKeyboardButton(text="🟢 Сначала бесплатная практика", callback_data="demo")],
        ]
    )
    await message.answer(
        "💳 Пакеты практик\n\n"
        "Лучше начать с бесплатной практики, а затем открыть полный маршрут. "
        "Если уже готовы — выберите подходящий пакет практик.",
        reply_markup=kb,
    )


@router.message(Command("progress"))
async def progress_cmd(message: Message):
    await asyncio.to_thread(_log_safe, _user_id(message), "funnel_progress_command", {})
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📈 Открыть анализ", callback_data="settings:state")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:main")],
        ]
    )
    await message.answer("📍 Прогресс и состояние доступны в разделе анализа.", reply_markup=kb)


@router.message(Command("help"))
async def help_cmd(message: Message):
    await asyncio.to_thread(_log_safe, _user_id(message), "funnel_help_command", {})
    await message.answer(HELP_TEXT, reply_markup=await kb_main_async(user_id=_user_id(message)))


@router.message(Command("site"))
async def site_cmd(message: Message):
    await asyncio.to_thread(_log_safe, _user_id(message), "funnel_site_command", {})
    await message.answer(SITE_TEXT)


@router.message(Command("privacy"))
async def privacy_cmd(message: Message):
    await asyncio.to_thread(_log_safe, _user_id(message), "funnel_privacy_command", {})
    await message.answer(PRIVACY_TEXT)
