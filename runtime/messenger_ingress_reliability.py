from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from aiohttp import web

from core.candidate_access import CandidateAccessBlocked, exclusive_candidate_enabled, require_candidate_actor, require_candidate_lease

from runtime import messenger_ingress as legacy
from runtime.messenger_payloads import PrivateEntryRejected, extract_max_message, extract_vk_message, max_event_key
from services.messenger.webhook_dedupe import InboundFailureResult, record_inbound_failure

log = logging.getLogger(__name__)


def _positive_int(name: str, default: int, *, minimum: int = 1, maximum: int = 100) -> int:
    raw = (os.getenv(name) or str(default)).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = int(default)
    return min(max(value, minimum), maximum)


def extraction_max_attempts() -> int:
    return _positive_int("MESSENGER_WEBHOOK_EXTRACTION_MAX_ATTEMPTS", 5, minimum=1, maximum=100)


async def _record_extraction_failure(
    *,
    platform: str,
    event_key: str,
    payload: dict[str, Any],
    reason: str,
) -> InboundFailureResult:
    result = await asyncio.to_thread(
        record_inbound_failure,
        platform,
        event_key,
        payload,
        reason,
        max_attempts=extraction_max_attempts(),
    )
    log.warning(
        "%s webhook extraction failure recorded: event_key=%s attempts=%s retryable=%s dead_lettered=%s recorded=%s",
        platform.upper(),
        result.event_key,
        result.attempts,
        result.retryable,
        result.dead_lettered,
        result.recorded,
    )
    return result


def _payload_from_body(body: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None



def _exclusive_vk_actor(payload: dict[str, Any], extracted: dict[str, Any] | None) -> None:
    if not exclusive_candidate_enabled():
        return
    require_candidate_lease()
    if payload.get("type") == "confirmation":
        return
    obj = payload.get("object")
    obj = obj if isinstance(obj, dict) else {}
    message = obj.get("message", obj)
    message = message if isinstance(message, dict) else {}
    actor = message.get("from_id") or message.get("user_id") or obj.get("from_id") or obj.get("user_id")
    if not extracted or str(actor) != extracted.get("external_user_id"):
        raise CandidateAccessBlocked("exclusive candidate requires explicit VK actor")
    peer = message.get("peer_id") or obj.get("peer_id")
    if peer is not None and str(peer) != str(actor):
        raise CandidateAccessBlocked("exclusive candidate requires private VK dialog")
    require_candidate_actor("vk", actor)


def _exclusive_max_actor(payload: dict[str, Any], extracted: dict[str, Any] | None) -> None:
    if not exclusive_candidate_enabled():
        return
    require_candidate_lease()
    message = payload.get("message")
    message = message if isinstance(message, dict) else {}
    callback = payload.get("callback") or payload.get("button") or payload.get("payload")
    callback = callback if isinstance(callback, dict) else {}
    sender = message.get("sender") or payload.get("sender") or callback.get("sender") or callback.get("user") or payload.get("user")
    sender = sender if isinstance(sender, dict) else {}
    actor = sender.get("user_id") or sender.get("id")
    if not extracted or str(actor) != extracted.get("external_user_id"):
        raise CandidateAccessBlocked("exclusive candidate requires explicit MAX actor")
    recipient = message.get("recipient") or payload.get("recipient") or {}
    if isinstance(recipient, dict) and recipient.get("chat_type") not in (None, "dialog"):
        raise CandidateAccessBlocked("exclusive candidate requires private MAX dialog")
    require_candidate_actor("max", actor)

async def vk_webhook(request: web.Request) -> web.Response:
    """Add finite extraction retries before delegating valid VK events."""

    payload = _payload_from_body(await request.text())
    if payload is None or not legacy._vk_secret_ok(payload):
        return await legacy.vk_webhook(request)

    event_type = str(payload.get("type") or "").strip()
    if exclusive_candidate_enabled():
        try:
            _exclusive_vk_actor(payload, extract_vk_message(payload) if event_type in legacy.VK_PROCESSABLE_EVENT_TYPES else None)
        except CandidateAccessBlocked:
            return web.Response(status=503, text="retry")
    if event_type not in legacy.VK_PROCESSABLE_EVENT_TYPES:
        return await legacy.vk_webhook(request)

    try:
        extracted = extract_vk_message(payload, report_private_rejection=True)
    except PrivateEntryRejected:
        # A recognized command rejected by the private-entry policy cannot
        # succeed on retry. Acknowledge it without storing a bearer or contact
        # message in the extraction dead-letter queue.
        if event_type == "message_event":
            await legacy._ack_vk_message_event(payload)
        return web.Response(text="ok")
    if extracted is not None:
        return await legacy.vk_webhook(request)

    if event_type == "message_event":
        await legacy._ack_vk_message_event(payload)
    event_key = legacy._vk_dedupe_key(payload)
    result = await _record_extraction_failure(
        platform="vk",
        event_key=event_key,
        payload=payload,
        reason=f"extraction_failed:event_type={event_type or 'unknown'}",
    )
    if result.retryable:
        return web.Response(status=503, text="retry")
    return web.Response(text="ok")


async def max_webhook(request: web.Request) -> web.Response:
    """Add finite extraction retries before delegating valid MAX updates."""

    payload = _payload_from_body(await request.text())
    if payload is None or not legacy._max_secret_ok(request, payload):
        return await legacy.max_webhook(request)

    update_type = str(
        payload.get("update_type")
        or payload.get("type")
        or payload.get("event_type")
        or payload.get("event")
        or ""
    ).strip()
    if exclusive_candidate_enabled():
        try:
            _exclusive_max_actor(payload, extract_max_message(payload) if update_type in legacy._MAX_PROCESSABLE_UPDATE_TYPES else None)
        except CandidateAccessBlocked:
            return web.json_response({"ok": False, "error": "retry"}, status=503)
    if update_type not in legacy._MAX_PROCESSABLE_UPDATE_TYPES:
        return await legacy.max_webhook(request)

    try:
        extracted = extract_max_message(payload, report_private_rejection=True)
    except PrivateEntryRejected:
        return web.json_response({"ok": True})
    if extracted is not None:
        return await legacy.max_webhook(request)

    event_key = max_event_key(payload)
    result = await _record_extraction_failure(
        platform="max",
        event_key=event_key,
        payload=payload,
        reason=f"extraction_failed:update_type={update_type or 'unknown'}",
    )
    if result.retryable:
        return web.json_response(
            {"ok": False, "error": "retry", "attempts": result.attempts, "dead_lettered": False},
            status=503,
        )
    return web.json_response(
        {"ok": True, "attempts": result.attempts, "dead_lettered": result.dead_lettered}
    )


__all__ = ["extraction_max_attempts", "max_webhook", "vk_webhook"]
