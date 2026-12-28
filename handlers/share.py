from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from core.callback_utils import safe_answer_callback

KeyboardButtonRequestUsers: Any
try:
    from aiogram.types import KeyboardButtonRequestUsers as _KeyboardButtonRequestUsers
    KeyboardButtonRequestUsers = _KeyboardButtonRequestUsers
except (ImportError, AttributeError):  # pragma: no cover
    KeyboardButtonRequestUsers = None

KeyboardButtonRequestUser: Any
try:
    from aiogram.types import KeyboardButtonRequestUser as _KeyboardButtonRequestUser
    KeyboardButtonRequestUser = _KeyboardButtonRequestUser
except (ImportError, AttributeError):  # pragma: no cover
    KeyboardButtonRequestUser = None

from keyboards.inline import kb_main_async
from services.bg import tm
from services.events import log_event
from services.messenger.links import build_entry_targets, build_share_targets, format_uncredited_invitation_targets
from services.pending import consume_pending, peek_pending, set_pending
from services.referrals import ReferralActor, read_referral_actor, referral_payload_for_actor
from services.promo_texts import get_share_template

router = Router()


def _callback_message(cb: CallbackQuery) -> Message | None:
    msg = cb.message
    return msg if isinstance(msg, Message) else None


def _private_actor(user, chat) -> ReferralActor | None:
    if (user is None or getattr(user, "is_bot", None) is not False
            or type(getattr(user, "id", None)) is not int or user.id <= 0
            or getattr(chat, "type", None) != "private" or getattr(chat, "id", None) != user.id):
        return None
    return read_referral_actor("telegram", str(user.id))


def _callback_identity(cb: CallbackQuery) -> tuple[ReferralActor, str, str] | None:
    user = cb.from_user
    actor = _private_actor(user, getattr(cb.message, "chat", None))
    if actor is None or user is None:
        return None
    from_name = (user.full_name or "").strip() or "друг"
    share_text = get_share_template().format(link="", from_name=from_name).strip()
    return actor, from_name, share_text


def _message_actor(message: Message) -> ReferralActor | None:
    return _private_actor(message.from_user, getattr(message, "chat", None))


def _share_unavailable() -> str:
    return ("Персональная ссылка для приглашения сейчас недоступна. "
            "Откройте /start в личном чате.\n" + format_uncredited_invitation_targets())


def _share_kb(referrer_user_id: int, text: str, back_cb: str = "menu:main", *, version: int = 1) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for item in build_share_targets(referrer_user_id, text=text, version=version):
        rows.append([InlineKeyboardButton(text=f"📨 Поделиться в {item['title']}", url=item["url"])])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _pick_user_keyboard(request_id: int) -> ReplyKeyboardMarkup | None:
    try:
        if KeyboardButtonRequestUsers is None:
            raise TypeError("modern picker unavailable")
        # The current Bot API supports a UsersShared response and exact request
        # identifier, with a single selected friend.
        button = KeyboardButton(text="👤 Выбрать друга",
                                request_users=KeyboardButtonRequestUsers(request_id=request_id, max_quantity=1))
    except (TypeError, ValueError):
        if KeyboardButtonRequestUser is None:
            return None
        try:
            button = KeyboardButton(text="👤 Выбрать друга",
                                    request_user=KeyboardButtonRequestUser(request_id=request_id))
        except (TypeError, ValueError):
            return None
    return ReplyKeyboardMarkup(
        keyboard=[[button], [KeyboardButton(text="❌ Отмена")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


@router.callback_query(F.data == "share:menu")
async def share_menu(cb: CallbackQuery) -> None:
    await safe_answer_callback(cb)

    msg = _callback_message(cb)
    identity = _callback_identity(cb)
    if msg is None:
        return
    if identity is None:
        await msg.answer(_share_unavailable())
        return
    actor, _from_name, share_text = identity
    payload = referral_payload_for_actor(actor)
    if not payload or not build_entry_targets(payload):
        await msg.answer(_share_unavailable())
        return
    uid = actor.account_id
    log_event(uid, "share_menu", {"mode": "platform_choice"})
    await msg.answer(
        "📣 Куда хотите посоветовать «Метротерапию»?\n\n"
        "Выберите мессенджер — ссылка для приглашения откроется в выбранном приложении.",
        reply_markup=_share_kb(uid, share_text, version=2 if payload.startswith("ref_v2_") else 1),
    )


@router.callback_query(F.data == "share:pick")
async def share_pick(cb: CallbackQuery) -> None:
    await safe_answer_callback(cb)

    msg = _callback_message(cb)
    identity = _callback_identity(cb)
    if msg is None:
        return
    if identity is None:
        await msg.answer(_share_unavailable())
        return
    actor, from_name, _share_text = identity
    payload = referral_payload_for_actor(actor)
    link = next((item["url"] for item in build_entry_targets(payload or "") if item["platform"] == "telegram"), "") if payload else ""
    if not link:
        await msg.answer(_share_unavailable())
        return
    uid = actor.account_id
    share_text = get_share_template().format(link=link, from_name=from_name)
    request_id = secrets.randbelow(2**31-1)+1
    keyboard = _pick_user_keyboard(request_id)
    if keyboard is None:
        await msg.answer("Выбор друга недоступен. Отправьте персональную ссылку вручную:\n" + link)
        return
    set_pending(uid, "share", {"link": link, "text": share_text, "from_name": from_name,
                                "actor": actor, "payload": payload, "request_id": request_id})
    log_event(uid, "share_pick", {"mode": "telegram_user_picker_legacy"})
    await msg.answer(
        "Выберите друга в Telegram, чтобы отправить ему рекомендацию.",
        reply_markup=keyboard,
    )


async def _deliver_share_messages(bot, uid: int, picked_ids: list[int], final: str) -> int:
    ok = 0
    for to_id in picked_ids[:1]:
        try:
            await asyncio.wait_for(bot.send_message(int(to_id), final), timeout=2.5)
            ok += 1
        except asyncio.TimeoutError:
            logging.getLogger(__name__).warning("share: send timeout", extra={"from_id": uid, "to_id": int(to_id)})
        except (TelegramForbiddenError, TelegramNotFound):
            logging.getLogger(__name__).debug("share: cannot deliver", extra={"from_id": uid, "to_id": int(to_id)})
        except (TelegramRetryAfter, TelegramNetworkError) as e:
            logging.getLogger(__name__).warning(
                "share: temporary telegram/network error",
                extra={"from_id": uid, "to_id": int(to_id), "err": str(e)},
            )
        except TelegramAPIError:
            logging.getLogger(__name__).exception("share: telegram api error", extra={"from_id": uid, "to_id": int(to_id)})
    return ok


async def _finalize_share_delivery(message: Message, actor: ReferralActor, payload: str,
                                   picked_ids: list[int], final: str, link: str) -> None:
    # Contact-picker delivery is scheduled asynchronously. Recheck the
    # exact account incarnation and issuance policy at the actual send edge.
    current_link = next((item["url"] for item in build_entry_targets(payload) if item["platform"] == "telegram"), "")
    if (_message_actor(message) != actor or referral_payload_for_actor(actor) != payload
            or not current_link or current_link != link):
        await message.answer(_share_unavailable())
        return
    uid = actor.account_id
    ok = await _deliver_share_messages(message.bot, uid, picked_ids, final)
    if ok:
        await message.answer("✅ Рекомендация отправлена.")
        log_event(uid, "share_sent_ok", {"picked": len(picked_ids), "sent": ok})
        return

    await message.answer(
        "⚠️ Telegram не дал отправить сообщение выбранному пользователю автоматически.\n"
        "Скорее всего, этот человек ещё не запускал бота.\n\n"
        "Отправьте ссылку вручную:\n" + (link or "(ссылка недоступна — проверьте username бота)"),
    )
    log_event(uid, "share_sent_fail", {"picked": len(picked_ids), "sent": ok})


@router.message(F.users_shared)
async def users_shared(message: Message) -> None:
    actor = _message_actor(message)
    if actor is None:
        return
    uid = actor.account_id
    peek = peek_pending(uid)
    data = peek.data or {} if peek else {}
    payload = data.get("payload")
    request_id = getattr(message.users_shared, "request_id", None)
    if (not peek or peek.kind != "share" or data.get("actor") != actor
            or type(request_id) is not int or request_id != data.get("request_id")
            or not isinstance(payload, str) or referral_payload_for_actor(actor) != payload):
        return
    p = consume_pending(uid, "share", expected_pending=peek)
    if not p:
        return

    try:
        shared = message.users_shared
        picked_ids = [int(u.user_id) for u in ((shared.users if shared is not None else []) or [])]
    except (AttributeError, TypeError, ValueError):
        picked_ids = []

    data = p.data or {}
    link = str(data.get("link") or "")
    from_name = str(data.get("from_name") or (message.from_user.full_name if message.from_user else "") or "друг").strip() or "друг"
    txt = str(data.get("text") or "")
    final = txt if "{link}" not in txt else txt.format(link=link, from_name=from_name)

    if not picked_ids:
        await message.answer(
            "Не удалось получить выбранного пользователя. Отправьте ссылку вручную:\n"
            + (link or "(ссылка недоступна — проверьте username бота)"),
            reply_markup=ReplyKeyboardRemove(),
        )
        await message.answer("Главное меню:", reply_markup=await kb_main_async(user_id=uid))
        log_event(uid, "share_pick_empty", {"picked": 0})
        return

    tm().create(_finalize_share_delivery(message, actor, payload, picked_ids[:1], final, link), name="share-delivery")
    await message.answer("✅ Друг выбран. Возвращаю в меню.", reply_markup=ReplyKeyboardRemove())
    await message.answer("Главное меню:", reply_markup=await kb_main_async(user_id=uid))


@router.message(F.text == "❌ Отмена")
async def cancel(message: Message) -> None:
    actor = _message_actor(message)
    if actor is None:
        return
    uid = actor.account_id
    pending = peek_pending(uid)
    if (pending is None or pending.kind != "share" or (pending.data or {}).get("actor") != actor
            or consume_pending(uid, "share", expected_pending=pending) is None):
        return
    await message.answer("Ок.", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        "Главное меню:",
        reply_markup=await kb_main_async(user_id=uid),
    )
