"""Private, explicitly requested local creative image inspection.

Incoming media is a temporary validation input, not a registered gateway asset,
an advertising draft, a provider upload, or an authorization to publish.
"""
from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path
from secrets import token_hex
from time import time
from typing import Any, BinaryIO, Callable, cast

from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit
from services.admin_permissions import VISUAL_CREATIVE_PERMISSION
from services.metrotherapy_visual_creatives import inspect_owner_supplied_ad_image

PREFIX = VISUAL_CREATIVE_PERMISSION + ":intake:"
_KEY = "admin_visual_local_intake"
_TTL = 300
_MAX_BYTES = 6 * 1024 * 1024
_INTAKE_LOCK = asyncio.Lock()
_MIME_BY_SUFFIX = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


class _BoundedWriter:
    """aiogram download writes only within the declared and configured limit."""

    def __init__(self, stream: BinaryIO, maximum: int):
        self.stream = stream
        self.maximum = maximum
        self.written = 0

    def write(self, data: bytes) -> int:
        if self.written + len(data) > self.maximum:
            raise ValueError("Полученный файл превышает допустимый размер.")
        written = self.stream.write(data)
        if written != len(data):
            raise OSError("incomplete temporary image write")
        self.written += written
        return written

    def flush(self) -> None:
        self.stream.flush()


def _button(text: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=PREFIX + action)


def _back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="К студии креативов", callback_data=VISUAL_CREATIVE_PERMISSION),
    ]])


def _private(message: Message | None) -> bool:
    return getattr(getattr(message, "chat", None), "type", None) == "private"


async def _flow(state: FSMContext, *, actor: int, chat: int) -> dict[str, Any] | None:
    data = (await state.get_data()).get(_KEY)
    if (await state.get_state() is not None or not isinstance(data, dict)
            or data.get("actor") != actor or data.get("chat") != chat
            or not isinstance(data.get("expires"), (int, float)) or data["expires"] <= time()):
        return None
    return data


async def _same(state: FSMContext, flow: dict[str, Any]) -> bool:
    return await _flow(state, actor=flow["actor"], chat=flow["chat"]) == flow


class IntakeReply(Filter):
    """Match only the explicit private image reply; do not capture arbitrary documents or /start."""

    async def __call__(self, message: Message, state: FSMContext) -> bool:
        if not _private(message) or message.document is None or message.from_user is None:
            return False
        flow = await _flow(state, actor=message.from_user.id, chat=message.chat.id)
        return bool(flow and flow.get("stage") == "await_file"
                    and getattr(message.reply_to_message, "message_id", None) == flow.get("prompt_id"))


def _document_metadata(document: Any) -> tuple[str, int]:
    suffix = Path(str(document.file_name or "")).suffix.lower()
    if suffix == ".mp4" or str(document.mime_type or "").lower().startswith("video/"):
        raise ValueError("Локальная проверка MP4 пока недоступна: нужен отдельный изолированный видеовалидатор. "
                         "Готовое видео кабинета доступно через отдельную рекламную заявку.")
    mime = _MIME_BY_SUFFIX.get(suffix)
    declared_mime = str(document.mime_type or "").strip().lower()
    if mime is None or declared_mime not in {"", "application/octet-stream", mime}:
        raise ValueError("Пришлите оригинал изображения документом JPEG или PNG, не архив и не ссылку.")
    size = document.file_size
    if type(size) is not int or not 0 < size <= _MAX_BYTES:
        raise ValueError("Нужен файл известного размера не больше 6 МБ.")
    return mime, size


async def run(
    cb: CallbackQuery, state: FSMContext, ctx: AdminCtx, *, can_access: Callable[[int], bool],
) -> bool:
    message = cb.message
    if not isinstance(message, Message) or not _private(message) or cb.from_user.id != ctx.uid:
        await safe_answer_callback(cb, "Локальная проверка доступна только в личном админ-чате.", show_alert=True)
        return True
    if not await asyncio.to_thread(can_access, ctx.uid):
        await safe_answer_callback(cb, "Недоступно.", show_alert=True)
        return True
    action, _, token = (cb.data or "").removeprefix(PREFIX).partition(":")
    if action == "begin" and not token:
        if await state.get_state() is not None:
            await safe_answer_callback(cb, "Сначала завершите другую открытую форму.", show_alert=True)
            return True
        prompt = await message.answer(
            "Ответьте именно на это сообщение оригиналом изображения как документом (JPEG или PNG, до 6 МБ). "
            "Проверьте, что материал разрешено использовать и в нём нет чужих персональных или медицинских данных. "
            "Бот временно прочитает файл только для локальной технической проверки и вычисления SHA-256; "
            "файл не будет зарегистрирован в шлюзе, отправлен в Директ или сохранён в медиатеке. "
            "Видео MP4 пока не проверяется локально.",
            reply_markup=ForceReply(),
        )
        if await state.get_state() is not None:
            await message.answer("Открылась другая форма. Повторите проверку позже.")
            return True
        token = token_hex(8)
        await state.update_data({_KEY: {
            "stage": "await_file", "actor": ctx.uid, "chat": message.chat.id,
            "token": token, "prompt_id": prompt.message_id, "expires": time() + _TTL,
        }})
        await safe_edit(cb, "Ожидаю ответ с файлом в течение пяти минут.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_button("Отмена", f"cancel:{token}")]]))
        return True
    flow = await _flow(state, actor=ctx.uid, chat=message.chat.id)
    if not flow or token != flow.get("token"):
        await safe_answer_callback(cb, "Проверка устарела. Начните заново.", show_alert=True)
        return True
    if action == "cancel":
        await state.update_data({_KEY: None})
        await safe_edit(cb, "Локальная проверка отменена. Рекламная заявка не создана.", reply_markup=_back())
        return True
    if action == "confirm" and flow.get("stage") == "review":
        receipt = flow.get("receipt")
        if (not isinstance(receipt, dict) or not isinstance(receipt.get("sha256"), str)
                or re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"]) is None):
            await safe_answer_callback(cb, "Результат проверки отсутствует.", show_alert=True)
            return True
        await state.update_data({_KEY: None})
        await safe_edit(cb, "Локальная техническая проверка подтверждена в этом чате.\n"
                        f"SHA-256: <code>{receipt['sha256']}</code>\n"
                        "Файл уже удалён из временного хранилища. Это не рекламная заявка, не согласование "
                        "отправки и не готовый актив Директа.", reply_markup=_back())
        return True
    await safe_answer_callback(cb, "Сначала получите результат проверки.", show_alert=True)
    return True


async def handle_document(
    message: Message, state: FSMContext, *, can_access: Callable[[int], bool],
) -> None:
    document = message.document
    bot = message.bot
    if message.from_user is None or document is None or bot is None or not await IntakeReply()(message, state):
        return
    uid, chat = message.from_user.id, message.chat.id
    flow = await _flow(state, actor=uid, chat=chat)
    if flow is None:
        return
    if not await asyncio.to_thread(can_access, uid):
        if await _same(state, flow):
            await state.update_data({_KEY: None})
        await message.answer("Недоступно.")
        return
    try:
        mime, size = _document_metadata(document)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    if _INTAKE_LOCK.locked():
        await message.answer("Идёт другая локальная проверка. Повторите ответ на исходный запрос позже.")
        return
    async with _INTAKE_LOCK:
        if not await _same(state, flow):
            return
        busy = {**flow, "stage": "validating"}
        await state.update_data({_KEY: busy})
        try:
            # Generated private directory, fixed filename, no file_id/filename
            # used as a path or persisted. Bounded download before native parse.
            with tempfile.TemporaryDirectory(prefix="metro-local-creative-") as directory:
                path = Path(directory) / "image"
                with path.open("xb") as stream:
                    path.chmod(0o600)
                    writer = _BoundedWriter(stream, min(size, _MAX_BYTES))
                    await asyncio.wait_for(
                        bot.download(document, destination=cast(BinaryIO, writer), timeout=30,
                                             chunk_size=65536, seek=False), timeout=40,
                    )
                    writer.flush()
                    if writer.written != size:
                        raise ValueError("Полученный размер файла не совпал с заявленным.")
                # A cancel/revocation during the download stops work before
                # native decoding, not merely before the final presentation.
                if not await _same(state, busy):
                    return
                if not await asyncio.to_thread(can_access, uid):
                    if await _same(state, busy):
                        await state.update_data({_KEY: None})
                    return
                if not await _same(state, busy):
                    return
                receipt = await asyncio.to_thread(inspect_owner_supplied_ad_image, path, expected_mime=mime)
                if receipt["size_bytes"] != size:
                    raise ValueError("Полученный размер файла изменился.")
        except ValueError:
            if await _same(state, busy):
                await state.update_data({_KEY: flow})
                await message.answer("Не удалось подтвердить размер, формат или целостность JPEG/PNG. "
                                     "Пришлите один неповреждённый кадр от 450 до 5000 пикселей, до 6 МБ.")
            return
        except (OSError, TelegramAPIError):
            if await _same(state, busy):
                await state.update_data({_KEY: flow})
                await message.answer("Не удалось безопасно прочитать файл. Повторите позже.")
            return
        except TimeoutError:
            if await _same(state, busy):
                await state.update_data({_KEY: flow})
                await message.answer("Истекло время получения файла. Повторите позже.")
            return
        # The temporary file is gone before a receipt is stored. Recheck both
        # current role and nonce so a canceled/revoked upload cannot be reviewed.
        if not await _same(state, busy):
            return
        if not await asyncio.to_thread(can_access, uid):
            if await _same(state, busy):
                await state.update_data({_KEY: None})
            return
        if not await _same(state, busy):
            return
        token = token_hex(8)
        await state.update_data({_KEY: {
            **flow, "token": token, "stage": "review", "receipt": receipt, "expires": time() + _TTL,
        }})
        await message.answer(
            "Локальная проверка файла пройдена: один корректный кадр JPEG/PNG, "
            "допустимые размеры и формат.\n"
            f"Тип: {receipt['mime_type']}\nРазмер: {receipt['size_bytes']} байт\n"
            f"SHA-256: <code>{receipt['sha256']}</code>\n"
            "Оригинал виден в вашем сообщении. Проверьте самостоятельно содержание и цены. "
            "Временная копия удалена. Ничего не зарегистрировано в шлюзе или рекламном кабинете.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_button("Подтвердить локальную проверку", f"confirm:{token}")],
                [_button("Отмена", f"cancel:{token}")],
            ]),
        )
