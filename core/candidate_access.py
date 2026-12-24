"""One actor and time boundary for an exclusive, temporary candidate trial.

This mode is not a production release: it requires a private root-controlled
lease for the exact immutable candidate, and refuses other actors without
acknowledging their ingress. Ordinary independent stage and production are
unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
from time import time
from typing import Any, Callable, TypeVar

from core.environment import normalize_app_env
from core.release_identity import BOOTED_RELEASE_SHA

PLATFORMS = frozenset({"telegram", "vk", "max"})
_ACTOR = re.compile(r"[1-9][0-9]{0,19}")
_MAX_LEASE_SECONDS = 1800


class CandidateAccessBlocked(RuntimeError):
    """Fixed diagnostic only; never includes external actor IDs or update contents."""


def exclusive_candidate_enabled() -> bool:
    return os.getenv("METRO_CANDIDATE_EXCLUSIVE_REUSE") == "1"


def candidate_actors() -> dict[str, frozenset[str]]:
    try:
        config = json.loads(os.getenv("METRO_CANDIDATE_PROOF_ACTORS", ""))
    except (ValueError, TypeError):
        return {}
    if not isinstance(config, dict) or set(config) != PLATFORMS:
        return {}
    result = {}
    for platform, values in config.items():
        if (not isinstance(values, list) or not values
                or not all(isinstance(item, str) and _ACTOR.fullmatch(item) for item in values)):
            return {}
        result[platform] = frozenset(values)
    return result


def candidate_actor_allowed(platform: str, external_user_id: str | int | None) -> bool:
    actor = str(external_user_id)
    return bool(_ACTOR.fullmatch(actor) and actor in candidate_actors().get(platform, frozenset()))


def _lease_payload_valid(payload: Any, *, sha: str | None, now: int) -> bool:
    if not sha or not isinstance(payload, dict) or payload.get("sha") != sha or payload.get("mode") != "exclusive-candidate":
        return False
    issued, expires, retired_pid = payload.get("issued_at"), payload.get("expires_at"), payload.get("retired_pid")
    return (type(issued) is int and type(expires) is int and type(retired_pid) is int and retired_pid > 1
            and issued <= now < expires <= issued + _MAX_LEASE_SECONDS)


def _read_lease() -> dict[str, Any]:
    raw = os.getenv("METRO_CANDIDATE_LEASE_PATH", "")
    path = Path(raw)
    root = Path(os.getenv("METRO_WRITABLE_ROOT", ""))
    try:
        if (not path.is_absolute() or not root.is_absolute() or not path.resolve().is_relative_to(root.resolve())
                or path.is_symlink() or not path.is_file() or path.parent.is_symlink()):
            raise CandidateAccessBlocked("exclusive candidate lease path is not a private state file")
        info, parent = path.stat(), path.parent.stat()
        if info.st_uid != 0 or parent.st_uid != 0 or info.st_mode & 0o022 or parent.st_mode & 0o022:
            raise CandidateAccessBlocked("exclusive candidate lease is not root controlled")
        with path.open("rb") as source:
            data = source.read(2049)
        if len(data) > 2048:
            raise CandidateAccessBlocked("exclusive candidate lease is too large")
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise CandidateAccessBlocked("exclusive candidate lease is invalid")
        return payload
    except (OSError, ValueError, UnicodeError) as exc:
        raise CandidateAccessBlocked("exclusive candidate lease is unavailable") from exc


def _validated_candidate_lease() -> dict[str, Any]:
    if normalize_app_env() != "stage" or os.getenv("METRO_CANDIDATE_PROOF_ENABLED") != "1":
        raise CandidateAccessBlocked("exclusive candidate requires explicit stage proof mode")
    if set(candidate_actors()) != PLATFORMS or any(len(users) != 1 for users in candidate_actors().values()):
        raise CandidateAccessBlocked("exclusive candidate requires one designated actor per channel")
    payload = _read_lease()
    if not _lease_payload_valid(payload, sha=BOOTED_RELEASE_SHA, now=int(time())):
        raise CandidateAccessBlocked("exclusive candidate lease is expired or does not bind this release")
    if Path(f"/proc/{payload['retired_pid']}").exists():
        raise CandidateAccessBlocked("original production process still exists")
    return payload


def require_candidate_lease() -> None:
    if exclusive_candidate_enabled():
        _validated_candidate_lease()


_T = TypeVar("_T")


def candidate_guarded_call(call: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Revalidate at actual provider worker entry, not before waiting for a thread."""
    require_candidate_lease()
    return call(*args, **kwargs)


@dataclass(frozen=True)
class CandidateDemoScope:
    actor_id: int
    issued_at: int
    expires_at: int

    def accepts(self, user_id: int, due_at: float) -> bool:
        return user_id == self.actor_id and self.issued_at <= due_at < self.expires_at - 10

    def job_window(self) -> tuple[str, str]:
        return (datetime.fromtimestamp(self.issued_at, timezone.utc).isoformat(),
                datetime.fromtimestamp(self.expires_at - 10, timezone.utc).isoformat())


def candidate_demo_scope() -> CandidateDemoScope | None:
    """The root-owned, exact-release lease must explicitly permit scheduled demo proof.

    This is not a general scheduler authorization. Missing/old leases default off.
    Only the designated Telegram actor can receive a scheduled PRE/reminder or the POST prompt for that delivered demo.
    """
    if not exclusive_candidate_enabled():
        return None
    payload = _validated_candidate_lease()
    if payload.get("scheduled_demo") is not True:
        return None
    actor_id = int(next(iter(candidate_actors()["telegram"])))
    if actor_id > 2**63 - 1:
        raise CandidateAccessBlocked("scheduled demo actor is outside the database identity range")
    return CandidateDemoScope(actor_id, payload["issued_at"], payload["expires_at"])


def validate_exclusive_startup() -> None:
    if not exclusive_candidate_enabled():
        return
    require_candidate_lease()
    if (os.getenv("METRO_DB_ENGINE") != "postgres" or os.getenv("TELEGRAM_TRANSPORT") != "polling"
            or os.getenv("LOAD_DOTENV") != "0"):
        raise CandidateAccessBlocked("exclusive candidate requires isolated PostgreSQL, polling and no dotenv loading")
    for key in ("PAYMENT_HTTP_ENABLED", "TELEGRAM_STARS_ENABLED", "AI_ENABLED", "PREWARM_ENABLED",
                "PRIVACY_EXPORT_HTTP_ENABLED", "GROWTH_AD_EXECUTION_ENABLED", "SOVEREIGN_ENABLED",
                "TELEGRAM_WEBHOOK_ENABLED", "TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED"):
        if os.getenv(key) != "0":
            raise CandidateAccessBlocked(f"{key} must be disabled in exclusive candidate")
    for key in ("PAY_PROVIDER_TOKEN", "YOOKASSA_SHOP_ID", "YOOKASSA_SECRET_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        if os.getenv(key):
            raise CandidateAccessBlocked(f"{key} is forbidden in exclusive candidate")


def require_candidate_actor(platform: str, external_user_id: str | int | None) -> None:
    if not exclusive_candidate_enabled():
        return
    require_candidate_lease()
    if not candidate_actor_allowed(platform, external_user_id):
        raise CandidateAccessBlocked("exclusive candidate received an undesignated actor")



_TELEGRAM_FREE_TRIAL_METHODS = frozenset({
    "getMe", "getUpdates", "getWebhookInfo", "deleteWebhook", "getFile",
    "sendMessage", "sendAudio", "sendPhoto", "sendDocument", "sendVoice", "sendVideo",
    "sendMediaGroup", "sendChatAction", "editMessageText", "editMessageCaption",
    "editMessageReplyMarkup", "answerCallbackQuery", "deleteMessage", "sendSticker",
    "copyMessage", "forwardMessage",
})


def require_free_trial_telegram_method(method: Any) -> None:
    if not exclusive_candidate_enabled():
        return
    require_candidate_lease()
    operation = getattr(method, "__api_method__", None)
    if operation not in _TELEGRAM_FREE_TRIAL_METHODS:
        raise CandidateAccessBlocked("Telegram operation is unavailable in the free maintenance trial")
    if operation == "deleteWebhook" and getattr(method, "drop_pending_updates", None) is not False:
        raise CandidateAccessBlocked("exclusive candidate cannot drop pending Telegram updates")
    for key in ("chat_id", "from_chat_id", "user_id"):
        actor = getattr(method, key, None)
        if actor is not None:
            require_candidate_actor("telegram", actor)

def telegram_update_actor(update: Any) -> int | None:
    """Only private, user-originated messages and callbacks are admitted."""
    callback = getattr(update, "callback_query", None)
    message = getattr(callback, "message", None) if callback else getattr(update, "message", None)
    user = getattr(callback if callback else message, "from_user", None)
    chat = getattr(message, "chat", None)
    actor = getattr(user, "id", None)
    if type(actor) is not int or getattr(chat, "type", None) != "private" or getattr(chat, "id", None) != actor:
        return None
    return actor


def require_telegram_candidate_batch(updates: Any) -> None:
    if not exclusive_candidate_enabled():
        return
    require_candidate_lease()
    if not isinstance(updates, list):
        raise CandidateAccessBlocked("exclusive candidate polling returned an invalid batch")
    # Validate the ENTIRE batch before returning it to aiogram. Its next
    # getUpdates offset otherwise acknowledges even a dropped user update.
    for update in updates:
        require_candidate_actor("telegram", telegram_update_actor(update))
