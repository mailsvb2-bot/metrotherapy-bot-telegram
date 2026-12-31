from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import TypedDict
from zoneinfo import ZoneInfo

TELEGRAM_API_ERROR: type[BaseException]

try:
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError as _TelegramAPIError
except ImportError:  # pragma: no cover
    Bot = object  # type: ignore[misc,assignment]
    TELEGRAM_API_ERROR = RuntimeError
else:
    TELEGRAM_API_ERROR = _TelegramAPIError

from core.runtime_env import env_int
from runtime.messenger_senders import MaxBotSender, TelegramBotSender, VkBotSender
from services.audio_anchor import pick_for_slot
from services.auto_audio_entitlement import (
    eligible_user_ids, has_current_auto_entitlement, has_entitlement, slot_time_for_user, slot_times_for_users,
)
from services.auto_audio_recovery import acquire_delivery_lock
from services.db import db, mark_delivery_once, unmark_delivery, was_delivered
from services.delivery_preferences import (DeliveryPolicyDecision, build_delivery_policy_decision, build_delivery_policy_decisions)
from services.events import log_event
from services.idempotency_keys import for_pre_score
from services.messenger.outbound import SenderRegistry, build_delivery_plan
from services.mood import create_session, find_pending_paid_session
from services.progress import get_index

log = logging.getLogger(__name__)

_AUTO_AUDIO_TELEMETRY_LAST_EMITTED: dict[tuple[int, str, str, str], float] = {}


def _telemetry_fingerprint(meta: dict[str, object]) -> str:
    for key in ("reason", "error_type"):
        value = meta.get(key)
        if value not in (None, ""):
            return f"{key}={value}"
    return ""


def _log_event_rate_limited(
    user_id: int,
    name: str,
    meta: dict[str, object],
    *,
    slot: str,
) -> bool:
    """Persist repetitive auto-audio telemetry at a bounded rate.

    The scheduler evaluates due candidates every second. Expected lock misses,
    quiet-hour blocks and provider failures must stay observable without turning
    the analytics table into a per-tick error log.
    """
    window_sec = env_int(
        "AUTO_AUDIO_TELEMETRY_WINDOW_SEC",
        3600,
        minimum=60,
        maximum=86_400,
    )
    key = (int(user_id), str(name), str(slot), _telemetry_fingerprint(meta))
    now = time.monotonic()
    previous = _AUTO_AUDIO_TELEMETRY_LAST_EMITTED.get(key)
    if previous is not None and now - previous < window_sec:
        return False
    _AUTO_AUDIO_TELEMETRY_LAST_EMITTED[key] = now
    log_event(int(user_id), str(name), meta)
    return True


class DueCandidate(TypedDict):
    uid: int
    slot: str
    policy: DeliveryPolicyDecision
    hm: str
    scheduled_now: bool


def _norm_hms(hm: str) -> tuple[int, int, int]:
    hm = (hm or "").strip()
    parts = hm.split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        s = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, TypeError, IndexError):
        return (0, 0, 0)
    return (max(0, min(23, h)), max(0, min(59, m)), max(0, min(59, s)))


def _plus_one_sec(h: int, m: int, s: int) -> tuple[int, int, int]:
    s += 1
    if s >= 60:
        s = 0
        m += 1
    if m >= 60:
        m = 0
        h = (h + 1) % 24
    return h, m, s


def _prompt_due_at(local_dt: datetime, hm: str) -> datetime:
    h, m, s = _norm_hms(hm)
    selected = local_dt.replace(hour=h, minute=m, second=s, microsecond=0)
    return selected + timedelta(seconds=1)


def _matches_slot_second(local_dt: datetime, hm: str) -> bool:
    h, m, s = _norm_hms(hm)
    th, tm, ts = _plus_one_sec(h, m, s)
    return f"{th:02d}:{tm:02d}:{ts:02d}" == local_dt.strftime("%H:%M:%S")


def _is_due_local_day(local_dt: datetime, hm: str) -> bool:
    due_at = _prompt_due_at(local_dt, hm)
    return local_dt.date() == due_at.date() and local_dt >= due_at


def _slot_time_for_user(uid: int, slot: str) -> str | None:
    """Return only an explicitly configured, cadence-allowed auto-delivery time."""

    return slot_time_for_user(int(uid), slot)


def _is_due_for_user(uid: int, slot: str, now_utc: datetime) -> tuple[bool, str, str | None]:
    """Point preflight for diagnostics and focused delivery probes.

    Bulk runtime delivery uses ``eligible_user_ids`` to avoid an N+1 entitlement
    query storm. Individual probes retain the canonical ``has_entitlement`` guard
    so no direct caller can bypass the practice-wallet/subscription source of truth.
    """

    policy = build_delivery_policy_decision(int(uid), slot, now_utc=now_utc)
    hm = _slot_time_for_user(uid, slot)
    if not hm:
        return False, policy.timezone, None
    local_now = now_utc.astimezone(ZoneInfo(policy.timezone))
    if not has_entitlement(int(uid), slot):
        return False, policy.timezone, hm
    if policy.blocked_by_quiet_hours:
        return False, policy.timezone, hm
    return _is_due_local_day(local_now, hm), policy.timezone, hm


def _collect_due_candidates(now_utc: datetime) -> list[DueCandidate]:
    out: list[DueCandidate] = []
    for slot in ("morning", "evening"):
        # eligible_user_ids() already applies the canonical practice-wallet or
        # subscription entitlement in bulk. Do not repeat has_entitlement() here:
        # that would recreate the old per-user DB query storm.
        eligible = eligible_user_ids(slot)
        times = slot_times_for_users(eligible, slot)
        policies = build_delivery_policy_decisions(list(times), slot, now_utc=now_utc)
        for uid in eligible:
            hm = times.get(uid)
            policy = policies.get(uid)
            if not hm or policy is None:
                continue
            local_now = now_utc.astimezone(ZoneInfo(policy.timezone))
            scheduled_now = _is_due_local_day(local_now, hm)
            if not scheduled_now:
                continue
            out.append(
                {
                    "uid": int(uid),
                    "slot": slot,
                    "policy": policy,
                    "hm": hm,
                    "scheduled_now": scheduled_now,
                }
            )
    return out


def _private_delivery_target(uid: int, channel: str) -> str | None:
    plan = build_delivery_plan(int(uid), preferred_platform=channel, fallback=channel)
    external = plan.external_user_id
    if plan.platform != channel or not external:
        return None
    if channel == "telegram" and (
        not external.isascii() or not external.isdecimal() or int(external) <= 0
    ):
        return None
    return external


def _candidate_is_current(item: DueCandidate, selected_at: datetime) -> bool:
    """The bulk candidate is a hint, not authorization for a later PRE send."""
    uid, slot = int(item["uid"]), item["slot"]
    before = item["policy"]
    current = datetime.now(timezone.utc)
    try:
        # A queued candidate must not reinterpret a different local day, slot
        # time, or route. Let the next bulk tick select the new policy instead.
        hm = _slot_time_for_user(uid, slot)
        if hm != item["hm"] or not hm:
            return False
        policy = build_delivery_policy_decision(uid, slot, now_utc=current)
        if (policy.blocked_by_quiet_hours or policy.timezone != before.timezone
                or policy.preferred_channel != before.preferred_channel
                or policy.resolved_channel != before.resolved_channel):
            return False
        tz = ZoneInfo(policy.timezone)
        local_now = current.astimezone(tz)
        if local_now.date() != selected_at.astimezone(tz).date() or not _is_due_local_day(local_now, hm):
            return False
        return (has_current_auto_entitlement(uid, slot)
                and _private_delivery_target(uid, policy.resolved_channel) is not None)
    except (sqlite3.Error, RuntimeError, ValueError, TypeError) as exc:  # validator: allow-wide-except
        log.warning("auto_audio candidate recheck failed error_type=%s", type(exc).__name__)
        return False


async def _send_pre_prompt(
    bot: Bot,
    uid: int,
    *,
    session_id: int,
    channel: str,
    senders: SenderRegistry,
) -> None:
    prompt = (
        "📍 Перед прослушиванием оцените своё состояние сейчас по шкале от -10 до +10.\n\n"
        "Просто ответьте одним числом, например: 3 или -2.\n"
        "После этого я сразу пришлю ваш аудиотранс."
    )
    external = _private_delivery_target(uid, channel)
    if external is None:
        raise RuntimeError(f"No current private route for channel={channel}")
    if channel == "telegram":
        from keyboards.inline import kb_mood_scale
        await bot.send_message(
            int(external),
            "📍 Перед прослушиванием: оцените своё состояние сейчас (−10 … +10):\n\n"
            "Нажмите оценку — и я сразу пришлю Вам аудиотранс.",
            reply_markup=kb_mood_scale(session_id, stage="pre"),
        )
        return
    sender = senders.get(channel)
    if sender is None:
        raise RuntimeError(f"No sender for channel={channel}")
    await sender.send_text(external, prompt)


async def _unmark_pre_score_lock(uid: int, kind: str, scheduled_at: str) -> None:
    try:
        await asyncio.to_thread(unmark_delivery, uid, kind, "pre_score_lock", scheduled_at)
    except sqlite3.Error:
        log.debug("pre_score_lock idempotency cleanup failed", exc_info=True)


def _safe_error_meta(exc: BaseException) -> dict[str, str]:
    return {"error_type": type(exc).__name__}


class PendingAutoSession(TypedDict):
    id: int
    pre_score: int | None


def _pending_auto_session(user_id: int, anchor_id: int) -> PendingAutoSession | None:
    """Return the unfinished paid session that owns this user/audio anchor.

    A pending row is not automatically proof that the current scheduler work is
    finished. In particular, a process/provider failure may happen after the row
    is created but before the PRE prompt is delivered. Keep the unique
    user/anchor invariant, but expose the existing session so the scheduler can
    resume the same journey instead of suppressing it forever.
    """

    try:
        uid = int(user_id)
        anchor = int(anchor_id)
    except (TypeError, ValueError):
        return None
    try:
        with db() as conn:
            row = conn.execute(
                """
                SELECT id, pre_score
                FROM mood_sessions
                WHERE user_id=?
                  AND anchor_id=?
                  AND audio_sent=0
                  AND source IN ('auto','settings')
                ORDER BY id DESC
                LIMIT 1
                """.strip(),
                (uid, anchor),
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "pre_score": int(row["pre_score"]) if row["pre_score"] is not None else None,
    }


def _has_pending_auto_session(user_id: int, anchor_id: int) -> bool:
    """Compatibility predicate for focused probes and race handling."""

    return _pending_auto_session(user_id, anchor_id) is not None


async def _process_due_candidate(
    bot: Bot,
    item: DueCandidate,
    *,
    now_utc: datetime,
    senders: SenderRegistry,
) -> None:
    uid = int(item["uid"])
    slot = str(item["slot"])
    policy = item["policy"]
    if policy.blocked_by_quiet_hours:
        _log_event_rate_limited(
            uid,
            "auto_audio_quiet_hours_block",
            {
                "slot": slot,
                "tz": policy.timezone,
                "preferred": policy.preferred_channel,
                "resolved": policy.resolved_channel,
                "next_allowed_at": (
                    policy.next_allowed_at.isoformat() if policy.next_allowed_at else None
                ),
            },
            slot=slot,
        )
        return

    tz_name = policy.timezone
    idx = await asyncio.to_thread(get_index, uid, slot)
    anchor = pick_for_slot(slot, idx)
    if not anchor:
        return

    local_day = now_utc.astimezone(ZoneInfo(tz_name)).date().isoformat()
    scheduled_at = for_pre_score(uid, local_day, slot)
    kind = "work" if slot == "morning" else "home"
    if await asyncio.to_thread(was_delivered, uid, kind, "pre_score", scheduled_at):
        return

    journey_lock = await asyncio.to_thread(
        acquire_delivery_lock,
        uid,
        "journey",
        "pre_prompt_lock",
        "active",
        final_stage=None,
        stale_after_seconds=env_int(
            "AUTO_AUDIO_PROMPT_RETRY_SECONDS",
            60,
            minimum=5,
            maximum=3600,
        ),
    )
    if not journey_lock.acquired:
        _log_event_rate_limited(
            uid,
            "idempotency_skip",
            {
                "stage": "pre_prompt_lock",
                "slot": slot,
                "scheduled_at": "active",
                "reason": journey_lock.reason,
            },
            slot=slot,
        )
        return

    if not await asyncio.to_thread(_candidate_is_current, item, now_utc):
        await asyncio.to_thread(unmark_delivery, uid, "journey", "pre_prompt_lock", "active")
        _log_event_rate_limited(uid, "auto_audio_candidate_stale",
                                {"slot": slot, "reason": "candidate_changed"}, slot=slot)
        return

    pending_any = await asyncio.to_thread(find_pending_paid_session, uid)
    if pending_any is not None and int(pending_any.anchor_id or 0) != int(anchor.anchor):
        await asyncio.to_thread(unmark_delivery, uid, "journey", "pre_prompt_lock", "active")
        _log_event_rate_limited(
            uid,
            "auto_audio_pending_pre_suppressed",
            {"slot": slot, "pending_session_id": pending_any.id},
            slot=slot,
        )
        return

    pending: PendingAutoSession | None
    if pending_any is not None:
        pending = {"id": int(pending_any.id), "pre_score": pending_any.pre_score}
    else:
        pending = await asyncio.to_thread(_pending_auto_session, uid, anchor.anchor)
    # If PRE was already recorded, the session has advanced to the actual audio
    # delivery step. Do not create another session or emit another PRE prompt;
    # the same callback/session remains retryable through mood_text_flow.
    if pending is not None and pending["pre_score"] is not None:
        await asyncio.to_thread(unmark_delivery, uid, "journey", "pre_prompt_lock", "active")
        return

    lock = await asyncio.to_thread(
        acquire_delivery_lock,
        uid,
        kind,
        "pre_score_lock",
        scheduled_at,
        final_stage="pre_score",
        stale_after_seconds=env_int(
            "AUTO_AUDIO_PROMPT_RETRY_SECONDS",
            60,
            minimum=5,
            maximum=3600,
        ),
    )
    if not lock.acquired:
        await asyncio.to_thread(unmark_delivery, uid, "journey", "pre_prompt_lock", "active")
        _log_event_rate_limited(
            uid,
            "idempotency_skip",
            {
                "stage": "pre_score_lock",
                "slot": slot,
                "scheduled_at": scheduled_at,
                "reason": lock.reason,
            },
            slot=slot,
        )
        return
    if lock.stale_reclaimed:
        log_event(
            uid,
            "auto_audio_stale_lock_reclaimed",
            {"stage": "pre_score_lock", "slot": slot, "scheduled_at": scheduled_at},
        )

    prompt_delivered = False
    stale_before_send = False
    try:
        if pending is not None:
            session_id = int(pending["id"])
        else:
            if not await asyncio.to_thread(_candidate_is_current, item, now_utc):
                stale_before_send = True
                return
            session_id = await asyncio.to_thread(
                create_session,
                uid,
                kind=kind,
                source="auto",
                day=local_day,
                slot=slot,
                scheduled_at=scheduled_at,
                anchor_id=anchor.anchor,
            )
        # A settings/entitlement write may have committed while establishing
        # the pending session. Keep that session for the next eligible resume;
        # do not send or mark a stale PRE attempt.
        if not await asyncio.to_thread(_candidate_is_current, item, now_utc):
            stale_before_send = True
            return
        await _send_pre_prompt(
            bot,
            uid,
            session_id=session_id,
            channel=policy.resolved_channel,
            senders=senders,
        )
        await asyncio.to_thread(mark_delivery_once, uid, kind, "pre_score", scheduled_at)
        prompt_delivered = True
        log_event(
            uid,
            "auto_audio_prompted",
            {
                "slot": slot,
                "anchor": anchor.anchor,
                "day": local_day,
                "channel": policy.resolved_channel,
                "preferred": policy.preferred_channel,
                "tz": tz_name,
            },
        )
        if policy.fallback_used:
            log_event(
                uid,
                "auto_audio_channel_fallback",
                {
                    "slot": slot,
                    "preferred": policy.preferred_channel,
                    "resolved": policy.resolved_channel,
                    "tz": tz_name,
                },
            )
    except asyncio.CancelledError:
        raise
    except sqlite3.IntegrityError as exc:
        if await asyncio.to_thread(_has_pending_auto_session, uid, anchor.anchor):
            return
        _log_event_rate_limited(
            uid,
            "auto_audio_error",
            {
                "slot": slot,
                "channel": policy.resolved_channel,
                **_safe_error_meta(exc),
            },
            slot=slot,
        )
    except TELEGRAM_API_ERROR as exc:
        _log_event_rate_limited(
            uid,
            "auto_audio_telegram_delivery_error",
            {
                "slot": slot,
                "channel": policy.resolved_channel,
                **_safe_error_meta(exc),
            },
            slot=slot,
        )
    except (sqlite3.Error, RuntimeError, ValueError, TypeError, OSError, asyncio.TimeoutError) as exc:  # validator: allow-wide-except
        _log_event_rate_limited(
            uid,
            "auto_audio_error",
            {
                "slot": slot,
                "channel": policy.resolved_channel,
                **_safe_error_meta(exc),
            },
            slot=slot,
        )
    finally:
        # Keep a failed prompt lock until its short stale timeout. Without this,
        # the one-second scheduler would immediately hammer Telegram/provider
        # again. A successful prompt can release the lock immediately because the
        # final PRE marker is already authoritative.
        if prompt_delivered or stale_before_send:
            await _unmark_pre_score_lock(uid, kind, scheduled_at)
        if stale_before_send:
            _log_event_rate_limited(uid, "auto_audio_candidate_stale",
                                    {"slot": slot, "reason": "candidate_changed"}, slot=slot)
        await asyncio.to_thread(unmark_delivery, uid, "journey", "pre_prompt_lock", "active")


async def _run_candidate_workers(
    bot: Bot,
    due_candidates: list[DueCandidate],
    *,
    now_utc: datetime,
    senders: SenderRegistry,
) -> None:
    if not due_candidates:
        return
    worker_count = min(
        len(due_candidates),
        env_int("AUTO_AUDIO_WORKERS", 4, minimum=1, maximum=32),
    )
    queue: asyncio.Queue[DueCandidate] = asyncio.Queue()
    for item in due_candidates:
        queue.put_nowait(item)

    async def _worker() -> None:
        while True:
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                await _process_due_candidate(
                    bot,
                    item,
                    now_utc=now_utc,
                    senders=senders,
                )
            finally:
                queue.task_done()

    async with asyncio.TaskGroup() as task_group:
        for _ in range(worker_count):
            task_group.create_task(_worker())


async def tick(bot: Bot) -> None:
    try:
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        senders = SenderRegistry(
            telegram=TelegramBotSender(bot),
            max=MaxBotSender(),
            vk=VkBotSender(),
        )
        due_candidates = await asyncio.to_thread(_collect_due_candidates, now_utc)
        await _run_candidate_workers(
            bot,
            due_candidates,
            now_utc=now_utc,
            senders=senders,
        )
    except asyncio.CancelledError:
        raise
    except (sqlite3.Error, RuntimeError, ValueError, TypeError, OSError, asyncio.TimeoutError) as exc:  # validator: allow-wide-except
        log.error("auto_audio.tick failed error_type=%s", type(exc).__name__)
