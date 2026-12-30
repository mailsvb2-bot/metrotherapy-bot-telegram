"""Private Telegram ingress for existing canonical account-owned practice routes."""
from __future__ import annotations

import asyncio
import sqlite3

from aiogram.types import Message, User

from services.accounts.identity import (
    AccountIdentityConflict,
    AccountIdentitySnapshotUnavailable,
    read_account_identity_binding,
)
from services.messenger.entrypoints import register_user_entry

PROFILE_RETRY = "Не удалось подтвердить Ваш профиль. Откройте личный чат и отправьте /start."


def _resolve_existing_or_ordinary(user: User) -> int | None:
    actor = int(user.id)
    ext = str(actor)
    binding = read_account_identity_binding("telegram", ext, legacy_user_id=actor)
    if binding.account_id is None:
        # Never silently attach an existing unmatched account. A fresh ordinary
        # Telegram profile can enter through the existing first-seen owner.
        if binding.legacy_status is not None:
            return None
        registered = register_user_entry(
            actor,
            platform="telegram",
            external_user_id=ext,
            username=user.username,
            first_name=user.first_name,
        )
        binding = read_account_identity_binding("telegram", ext)
        if binding.account_id != registered.user_id:
            return None
    if (
        binding.account_id is None
        or binding.account_id <= 0
        or binding.status != "active"
        or (binding.account_id != actor and not binding.verified_at)
    ):
        return None
    return binding.account_id


async def private_telegram_account(message: Message | None, user: User | None) -> int | None:
    """Resolve provider-confirmed private actor; never use a foreign chat id."""
    chat = getattr(message, "chat", None)
    if (
        message is None
        or user is None
        or getattr(user, "is_bot", None) is not False
        or type(user.id) is not int
        or user.id <= 0
        or user.id >= 2**52
        or getattr(chat, "type", None) != "private"
        or getattr(chat, "id", None) != user.id
    ):
        return None
    try:
        account = await asyncio.to_thread(_resolve_existing_or_ordinary, user)
    except (sqlite3.Error, OSError):
        account = None
    except (AccountIdentityConflict, AccountIdentitySnapshotUnavailable):
        account = None
    if account is None:
        await message.answer(PROFILE_RETRY)
    return account
