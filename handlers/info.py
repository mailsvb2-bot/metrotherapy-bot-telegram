from __future__ import annotations

import asyncio
import logging
import sqlite3

from aiogram import Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from core.callback_utils import safe_answer_callback
from keyboards.inline import kb_back_main
from services.privacy_controls import erase_user_behavioral_data
from services.accounts.identity import AccountIdentityConflict, resolve_account_for_identity
from services.growth_click_tracking import (
    MEASUREMENT_WITHDRAWAL_FAILED, MEASUREMENT_WITHDRAWAL_TEXT, MeasurementWithdrawalError, withdraw_local_measurement,
    external_conversion_privacy_action, external_conversion_privacy_reply,
)
from services.privacy_export_links import issue_privacy_export_url, privacy_export_ttl_minutes

router = Router()
log = logging.getLogger(__name__)

SUPPORT_TEXT = (
    "Если у Вас возникли вопросы — напишите в поддержку:\n"
    "@metrotherapysupportbot\n\n"
    "Если Telegram не открывает упоминание, можно перейти по ссылке:\n"
    "https://t.me/metrotherapysupportbot"
)

POLICY_URL = "https://t.me/metrotherapyprivacy"


def _callback_message(cb: CallbackQuery) -> Message | None:
    message = cb.message
    return message if isinstance(message, Message) else None


def _message_user_id(message: Message) -> int | None:
    user = message.from_user
    return int(user.id) if user is not None else None


def _delete_confirmed(text: str | None) -> bool:
    parts = str(text or "").strip().split(maxsplit=1)
    return len(parts) == 2 and parts[1].strip().upper() == "CONFIRM"


def _export_confirmed(text: str | None) -> bool:
    parts = str(text or "").strip().split(maxsplit=1)
    if len(parts) != 2 or parts[1].strip().upper() != "CONFIRM":
        return False
    command = parts[0].strip().casefold().split("@", maxsplit=1)[0]
    return command == "/mydata"


def _is_private_chat(message: Message) -> bool:
    chat = getattr(message, "chat", None)
    raw_type = getattr(chat, "type", None)
    value = getattr(raw_type, "value", raw_type)
    return str(value or "").strip().casefold() == ChatType.PRIVATE.value


@router.callback_query(lambda c: (c.data or "") == "info:support")
async def cb_support(cb: CallbackQuery):
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    if message is None:
        return
    await message.answer(SUPPORT_TEXT, reply_markup=kb_back_main())


@router.callback_query(lambda c: (c.data or "") == "info:policy")
async def cb_policy(cb: CallbackQuery):
    await safe_answer_callback(cb)
    message = _callback_message(cb)
    if message is None:
        return
    await message.answer(
        f"🔐 Политика конфиденциальности:\n{POLICY_URL}\n\n"
        "Получить копию своих данных: /mydata — затем /mydata CONFIRM\n"
        "Удалить поведенческие данные: /deletemydata\n"
        "Отключить локальный рекламный учёт: /measurementoff\n"
        "Внешние рекламные конверсии: /conversionprivacy — сохранить отдельный отказ: /conversionoff",
        reply_markup=kb_back_main(),
    )


def _withdraw_telegram_measurement(user_id: int) -> None:
    try:
        account = resolve_account_for_identity("telegram", str(user_id), proposed_user_id=user_id)
    except AccountIdentityConflict as exc:
        raise MeasurementWithdrawalError("measurement_actor_conflict") from exc
    if account is None:
        raise MeasurementWithdrawalError("measurement_actor_not_resolved")
    withdraw_local_measurement(account, platform="telegram")


@router.message(Command("measurementoff"))
async def cmd_measurement_off(message: Message) -> None:
    user_id = _message_user_id(message)
    if user_id is None:
        return
    if not _is_private_chat(message):
        await message.answer("Отключение учёта доступно только в личном чате с ботом.")
        return
    if len(str(message.text or "").split()) != 1:
        await message.answer("Отправьте /measurementoff без дополнительных слов.")
        return
    try:
        await asyncio.to_thread(_withdraw_telegram_measurement, user_id)
    except (sqlite3.Error, OSError, MeasurementWithdrawalError):
        await message.answer(MEASUREMENT_WITHDRAWAL_FAILED)
        return
    await message.answer(MEASUREMENT_WITHDRAWAL_TEXT)


@router.message(Command("conversionprivacy", "conversionoff"))
async def cmd_external_conversion_privacy(message: Message) -> None:
    user_id = _message_user_id(message)
    action = external_conversion_privacy_action(message.text or "")
    if user_id is None or not _is_private_chat(message) or getattr(message.chat, "id", None) != user_id:
        return
    if action is None:
        await message.answer("Отправьте /conversionprivacy или /conversionoff без дополнительных слов.")
        return
    def reply() -> str:
        try:
            account = resolve_account_for_identity("telegram", str(user_id), proposed_user_id=user_id)
        except AccountIdentityConflict as exc:
            raise MeasurementWithdrawalError("external_conversion_actor_conflict") from exc
        if account is None:
            raise MeasurementWithdrawalError("external_conversion_actor_not_resolved")
        return external_conversion_privacy_reply(account, platform="telegram", action=action)
    try:
        text = await asyncio.to_thread(reply)
    except (sqlite3.Error, OSError, MeasurementWithdrawalError):
        text = "Не удалось подтвердить настройку. Внешняя отправка по-прежнему заблокирована. Повторите /conversionprivacy позже."
    await message.answer(text)


async def _answer_export_failure(message: Message) -> None:
    await message.answer(
        "Не удалось подготовить экспорт данных. Повторите позже или напишите в поддержку: "
        "@metrotherapysupportbot"
    )


async def _handle_export_link_error(message: Message, user_id: int) -> None:
    log.exception("One-time user data export link failed: user_id=%s", user_id)
    await _answer_export_failure(message)


@router.message(Command("mydata"))
async def cmd_my_data(message: Message) -> None:
    user_id = _message_user_id(message)
    if user_id is None:
        return
    if not _is_private_chat(message):
        await message.answer(
            "🔐 Экспорт данных доступен только в личном чате с ботом. "
            "Откройте личный диалог и отправьте /mydata заново."
        )
        return
    if not _export_confirmed(message.text):
        await message.answer(
            "⚠️ Экспорт может содержать историю использования, оценки состояния и платёжные записи. "
            "После подтверждения бот создаст одноразовую HTTPS-ссылку; предпросмотр ссылки не запускает скачивание.\n\n"
            "Для подтверждения отправьте точно:\n"
            "/mydata CONFIRM"
        )
        return

    try:
        url = await asyncio.to_thread(
            issue_privacy_export_url,
            user_id,
            platform="telegram",
        )
    except sqlite3.Error:
        await _handle_export_link_error(message, user_id)
        return
    except RuntimeError:
        await _handle_export_link_error(message, user_id)
        return
    except OSError:
        await _handle_export_link_error(message, user_id)
        return
    except ValueError:
        await _handle_export_link_error(message, user_id)
        return
    except TypeError:
        await _handle_export_link_error(message, user_id)
        return
    if not url:
        log.error("One-time user data export link is unavailable: user_id=%s", user_id)
        await _answer_export_failure(message)
        return

    ttl = privacy_export_ttl_minutes()
    await message.answer(
        "🔐 Одноразовая ссылка на экспорт Ваших данных:\n"
        f"{url}\n\n"
        f"Ссылка действует не более {ttl} минут и позволяет скачать архив один раз. "
        "Сначала откроется страница подтверждения; предпросмотр мессенджера не расходует ссылку. "
        "Архив сжат, но не зашифрован — храните его в защищённом месте."
    )


async def _answer_erasure_failure(message: Message, user_id: int) -> None:
    log.exception("User data erasure failed: user_id=%s", user_id)
    await message.answer(
        "Не удалось выполнить удаление данных. Повторите позже или напишите в поддержку: "
        "@metrotherapysupportbot"
    )


@router.message(Command("deletemydata"))
async def cmd_delete_my_data(message: Message) -> None:
    user_id = _message_user_id(message)
    if user_id is None:
        return
    if not _delete_confirmed(message.text):
        await message.answer(
            "⚠️ Команда удалит поведенческую историю и очистит отображаемые данные профиля. "
            "Технический идентификатор канала, платёжные, возвратные и иные обязательные учётные записи "
            "сохраняются для исполнения оплаченного доступа, предотвращения повторных операций и требований учёта.\n\n"
            "Для подтверждения отправьте точно:\n"
            "/deletemydata CONFIRM"
        )
        return

    try:
        result = await asyncio.to_thread(
            erase_user_behavioral_data,
            user_id,
            reason="telegram_user_request",
        )
    except sqlite3.Error:
        await _answer_erasure_failure(message, user_id)
        return
    except RuntimeError:
        await _answer_erasure_failure(message, user_id)
        return
    except ValueError:
        await _answer_erasure_failure(message, user_id)
        return
    except TypeError:
        await _answer_erasure_failure(message, user_id)
        return

    deleted_rows = sum(int(value) for value in result.deleted_tables.values())
    await message.answer(
        "✅ Поведенческие данные удалены, отображаемые данные профиля очищены.\n"
        f"Удалено записей: {deleted_rows}.\n"
        "Технический идентификатор канала, платёжные и иные обязательные учётные записи сохранены "
        "для работы оплаченного доступа и требований учёта."
    )
