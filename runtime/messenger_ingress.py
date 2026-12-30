from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from typing import Any

from aiohttp import web

from config.settings import settings
from runtime.messenger_payloads import (
    extract_max_message,
    extract_vk_message,
    max_event_key,
    normalise_messenger_text,
    text_from_max_payload,
    text_from_vk_payload,
    vk_event_key,
)
from runtime.messenger_demo_prewarm import prewarm_selected_demo_media
from runtime.messenger_senders import MessengerTransportError, VkBotSender
from services.acquisition_attribution import unmeasured_start_meta
from services.growth_click_tracking import handle_direct_measurement_entry, record_measured_start_safe
from services.bg import tm
from services.events import log_event, log_runtime_event
from services.gift_claims import claim_gift_token, is_gift_token, normalize_gift_token
from services.messenger.delivery_outbox import persist_reply_bundle
from services.messenger.entrypoints import register_user_entry
from services.messenger.observability import classify_messenger_action, log_payload_normalized
from services.messenger.text_ui_router import MessengerReply, handle_incoming_text
from services.messenger.webhook_dedupe import InboundClaim, InboundClaimRetired, fail_inbound_event, try_claim_inbound_event

log = logging.getLogger(__name__)

VK_PROCESSABLE_EVENT_TYPES = {"message_new", "message_event"}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _app_env() -> str:
    return (os.getenv("APP_ENV") or getattr(settings, "APP_ENV", "") or "dev").strip().lower()


def _deployed_env() -> bool:
    return _app_env() in {"prod", "production", "stage", "staging"}


def _allow_insecure_messenger_webhooks() -> bool:
    if _deployed_env():
        return False
    return _env_bool("ALLOW_INSECURE_MESSENGER_WEBHOOKS", False)


def _allow_legacy_max_secret_sources() -> bool:
    return not _deployed_env() and _env_bool("ALLOW_LEGACY_MAX_WEBHOOK_SECRET_SOURCES", False)


def _provided_max_secret(request: web.Request, payload: dict) -> str:
    header_value = (
        request.headers.get("X-Max-Webhook-Secret")
        or request.headers.get("X-Webhook-Secret")
        or request.headers.get("X-Metrotherapy-Webhook-Secret")
        or ""
    ).strip()
    if header_value or not _allow_legacy_max_secret_sources():
        return header_value
    return str(request.query.get("secret") or payload.get("secret") or "").strip()


def _max_secret_ok(request: web.Request, payload: dict) -> bool:
    expected = (getattr(settings, "MAX_WEBHOOK_SECRET", "") or "").strip()
    if not expected:
        return _allow_insecure_messenger_webhooks()
    provided = _provided_max_secret(request, payload)
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _vk_secret_ok(payload: dict) -> bool:
    expected = (getattr(settings, "VK_SECRET", "") or "").strip()
    provided = (payload.get("secret") or "").strip()
    if not expected:
        return _allow_insecure_messenger_webhooks()
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _is_acquisition_start_payload(raw: str) -> bool:
    lowered = str(raw or "").strip().casefold()
    if lowered == "site" or lowered.startswith("acq_"):
        return True
    if lowered.startswith("ad_") and lowered[3:].isdigit():
        return True
    return lowered.startswith((
        "src_", "source_", "utm_source_", "src=", "source=", "utm_source=",
    ))


def _entry_start_text(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return raw
    lowered = raw.casefold()
    if lowered.startswith("/start ") or lowered.startswith("start "):
        payload = raw.split(maxsplit=1)[1].strip()
        return f"/start {payload}" if payload else "start"
    if lowered.startswith(("bridge_", "ref_", "gift_")) or _is_acquisition_start_payload(raw):
        return f"/start {raw}"
    return raw


def _log_acquisition_start_if_needed(user_id: int, *, platform: str, normalized_text: str) -> None:
    raw = str(normalized_text or "").strip()
    lowered = raw.casefold()
    if lowered in {"start", "/start"}:
        payload = ""
    elif lowered.startswith("/start "):
        payload = raw.split(maxsplit=1)[1].strip()
    else:
        return
    if record_measured_start_safe(user_id, platform=platform, payload=payload):
        return
    meta = unmeasured_start_meta(payload, platform=platform)
    log_runtime_event(
        int(user_id), event_type="funnel_start_command", payload=meta, source=platform
    )


def _claim_replies_if_needed(*, platform: str, extracted: dict) -> tuple[int, list[MessengerReply]] | None:
    text = normalise_messenger_text(extracted["text"])
    token = normalize_gift_token(text)
    if not is_gift_token(token):
        return None
    entry = register_user_entry(
        extracted["user_id"],
        platform=platform,
        external_user_id=extracted["external_user_id"],
        username=extracted["username"],
        display_name=extracted["display_name"],
        first_name=extracted["first_name"],
        start_payload=token,
    )
    result = claim_gift_token(
        gift_token=token,
        recipient_user_id=int(entry.user_id),
        platform=platform,
        recipient_external_user_id=str(extracted["external_user_id"]),
    )
    return int(entry.user_id), [MessengerReply(text=result.message)]


def _explicit_score_route_text(raw: str | None) -> str | None:
    compact = str(raw or "").strip().casefold().replace("−", "-")
    if compact.startswith("mood:"):
        parts = compact.split(":")
        if len(parts) >= 4 and parts[1] in {"pre", "post"}:
            stage = parts[1]
            sid = parts[2] or "0"
            try:
                score = int(parts[-1])
            except ValueError:
                return None
            if -10 <= score <= 10:
                return f"mood:{stage}:{sid}:{score}"
    if compact in {"score:1", "score=1"}:
        return "+1"
    if compact in {"score:2", "score=2"}:
        return "+2"
    return None


def _max_score_route_text(payload: dict[str, Any]) -> str | None:
    message = payload.get("message") or {}
    body = message.get("body") if isinstance(message, dict) else {}
    if not isinstance(body, dict):
        body = {}
    callback = payload.get("callback") or payload.get("button") or payload.get("payload") or {}
    if not isinstance(callback, dict):
        callback = {}
    candidates = [
        body.get("payload"),
        body.get("button"),
        body.get("callback"),
        message.get("payload") if isinstance(message, dict) else None,
        message.get("button") if isinstance(message, dict) else None,
        message.get("callback") if isinstance(message, dict) else None,
        callback,
        payload.get("payload"),
        payload.get("button"),
        payload.get("callback"),
    ]
    for candidate in candidates:
        score_text = _explicit_score_route_text(text_from_max_payload(candidate))
        if score_text:
            return score_text
    return None


def _vk_score_route_text(payload: dict[str, Any]) -> str | None:
    obj = payload.get("object") or {}
    if not isinstance(obj, dict):
        obj = {}
    message = obj.get("message") or {}
    if not isinstance(message, dict):
        message = {}

    candidates = [
        obj.get("payload"),
        obj.get("button"),
        obj.get("callback"),
        message.get("payload"),
        message.get("button"),
        message.get("callback"),
        payload.get("payload"),
        payload.get("button"),
        payload.get("callback"),
        obj,
        message,
    ]
    for candidate in candidates:
        score_text = _explicit_score_route_text(text_from_vk_payload(candidate))
        if score_text:
            return score_text
    return None


def _vk_dedupe_key(payload: dict[str, Any]) -> str:
    obj = payload.get("object") or {}
    if isinstance(obj, dict):
        event_id = str(obj.get("event_id") or "").strip()
        user_id = str(obj.get("user_id") or obj.get("peer_id") or "").strip()
        if event_id and user_id:
            return f"{event_id}:{user_id}"
        if event_id:
            return event_id
    return vk_event_key(payload)


def _vk_event_context(payload: dict[str, Any]) -> tuple[str, str, str] | None:
    obj = payload.get("object") or {}
    if not isinstance(obj, dict):
        return None
    event_id = str(obj.get("event_id") or "").strip()
    user_id = str(obj.get("user_id") or "").strip()
    peer_id = str(obj.get("peer_id") or user_id).strip()
    if not event_id or not user_id:
        return None
    return event_id, user_id, peer_id


async def _ack_vk_message_event(payload: dict[str, Any]) -> None:
    if not _env_bool("VK_CALLBACK_SNACKBAR_ENABLED", False):
        return
    context = _vk_event_context(payload)
    if context is None:
        return
    event_id, user_id, peer_id = context
    try:
        await VkBotSender().answer_message_event(event_id=event_id, user_id=user_id, peer_id=peer_id)
        log.info("VK message_event acknowledged")
    except MessengerTransportError:
        log.exception("VK message_event acknowledgement failed")


class _InboundInFlight(Exception):
    """Another request is still responsible; no reply has been committed."""


def _process_and_persist(
    *,
    platform: str,
    event_key: str,
    payload: dict[str, Any],
    extracted: dict[str, Any],
    normalized_text: str,
    event_type: str,
) -> tuple[bool, int, int]:
    """Own the synchronous DB/business boundary outside the aiohttp event loop."""

    # Defense in depth: no bearer gift from a group or unknown envelope can
    # reach registration, claiming, attribution, or the durable reply queue,
    # even if a future adapter bypasses the common native payload extractor.
    if (is_gift_token(normalized_text) or is_gift_token(extracted.get("text"))) and extracted.get("private_entry") is not True:
        return False, 0, 0
    claim = try_claim_inbound_event(platform, event_key, payload)
    if claim.state == InboundClaim.IN_FLIGHT:
        raise _InboundInFlight
    if claim.state == InboundClaim.FINAL:
        return False, 0, 0

    try:
        log_payload_normalized(
            platform=platform,
            user_id=extracted["user_id"],
            raw_text=extracted["text"],
            normalized_text=normalized_text,
            event_key=event_key,
        )
        from services.messenger.admin_growth_budget import handle_native_budget_command

        budget_result = handle_native_budget_command(platform=platform, payload=payload, extracted=extracted,
                                                      text=normalized_text)
        claim_result = None if budget_result is not None else _claim_replies_if_needed(
            platform=platform,
            extracted={**extracted, "text": normalized_text},
        )
        if budget_result is not None:
            canonical_user_id, replies = budget_result
            action = "admin_growth_budget"
        elif claim_result is not None:
            canonical_user_id, replies = claim_result
            action = "gift_claim"
        else:
            referral_ref = str(extracted.get("referral_ref") or "") if extracted.get("private_entry") is True else ""
            if referral_ref:
                # A verified VK ref is functional, not advertising consent.
                # Preserve the user's actual command after canonical attribution.
                referral_entry = register_user_entry(
                    extracted["user_id"], platform=platform, external_user_id=extracted["external_user_id"],
                    username=extracted["username"], display_name=extracted["display_name"],
                    first_name=extracted["first_name"], start_payload=referral_ref,
                )
                # VK ref is an entry independent of the actual command, which
                # may already open a tariff. Close the prior measured interval
                # before its action is executed, without storing the ref token.
                log_runtime_event(int(referral_entry.user_id), event_type="funnel_start_command", source=platform,
                                  payload=unmeasured_start_meta(referral_ref, platform=platform))
            canonical_user_id, replies = handle_incoming_text(
                extracted["user_id"],
                platform=platform,
                external_user_id=extracted["external_user_id"],
                text=normalized_text,
                username=extracted["username"],
                display_name=extracted["display_name"],
                first_name=extracted["first_name"],
            )
            action = classify_messenger_action(normalized_text)
            # Only a confirmed private entry can establish or reset
            # account-level acquisition history. A group or incomplete native
            # envelope must not silently overwrite an earlier receipt.
            if extracted.get("private_entry") is True:
                measurement_ref = str(extracted.get("measurement_ref") or "")
                direct_payload = measurement_ref or (normalized_text.split(maxsplit=1)[1]
                                                      if normalized_text.casefold().startswith("/start ") else "")
                direct_reply = handle_direct_measurement_entry(int(canonical_user_id), platform=platform, payload=direct_payload)
                if direct_reply is not None:
                    if direct_reply:
                        replies = [*replies, MessengerReply(text=direct_reply)]
                elif not (measurement_ref and record_measured_start_safe(
                    int(canonical_user_id), platform=platform, payload=measurement_ref
                )):
                    if referral_ref:
                        # The accepted native entry already owns this start. A
                        # distinct explicit measurement ticket in the user's text
                        # still goes through its existing consent redeemer.
                        record_measured_start_safe(int(canonical_user_id), platform=platform, payload=direct_payload)
                    # Back/Main menu is normalized to the same "start" UI
                    # action; it must not create a new unmeasured acquisition.
                    elif normalized_text.casefold() not in {"start", "/start"} or extracted.get("entry_requested") is True:
                        _log_acquisition_start_if_needed(
                            int(canonical_user_id), platform=platform, normalized_text=normalized_text
                        )

        log.info(
            "%s %s processed: canonical_user_id=%s action=%s replies=%s",
            platform.upper(),
            event_type,
            canonical_user_id,
            action,
            len(replies),
        )
        log_event(
            canonical_user_id,
            f"{platform}_webhook_inbound",
            {"action": action, "text_len": len(str(extracted["text"] or "")), "replies": len(replies)},
        )
        persist_reply_bundle(
            platform=platform,
            external_user_id=extracted["external_user_id"],
            canonical_user_id=int(canonical_user_id),
            event_key=event_key,
            replies=list(replies),
            action=action,
            claim_attempt=claim.attempt,
        )
        return True, int(canonical_user_id), len(replies)
    except InboundClaimRetired:
        raise
    except Exception as exc:
        fail_inbound_event(platform, event_key, payload, type(exc).__name__, attempt=claim.attempt)
        raise


def _schedule_demo_prewarm(*, platform: str, external_user_id: str, normalized_text: str) -> None:
    action = classify_messenger_action(normalized_text)
    if action not in {"demo_work", "demo_home"}:
        return
    tm().create(
        prewarm_selected_demo_media(
            platform=platform,
            external_user_id=str(external_user_id),
            action=action,
        ),
        name=f"{platform}-demo-prewarm-{action}",
    )


async def vk_webhook(request: web.Request) -> web.Response:
    body = await request.text()
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return web.Response(status=400, text="invalid json")
    if not isinstance(payload, dict):
        return web.Response(status=400, text="bad payload")
    if not _vk_secret_ok(payload):
        log.warning("VK webhook rejected: bad or missing secret")
        return web.Response(status=403, text="forbidden")

    event_type = (payload.get("type") or "").strip()
    if event_type == "confirmation":
        return web.Response(text=(settings.VK_CONFIRMATION_TOKEN or "").strip())
    if event_type not in VK_PROCESSABLE_EVENT_TYPES:
        return web.Response(text="ok")
    if event_type == "message_event":
        await _ack_vk_message_event(payload)

    extracted = extract_vk_message(payload)
    if not extracted:
        return web.Response(text="ok")

    event_key = _vk_dedupe_key(payload)
    normalized_text = _entry_start_text(_vk_score_route_text(payload) or extracted["text"])
    try:
        processed, _, _ = await asyncio.to_thread(
            _process_and_persist,
            platform="vk",
            event_key=event_key,
            payload=payload,
            extracted=extracted,
            normalized_text=normalized_text,
            event_type=event_type,
        )
    except (_InboundInFlight, InboundClaimRetired):
        return web.Response(status=503, text="retry")
    except (RuntimeError, OSError, ValueError, TypeError, KeyError):
        log.exception("VK webhook processing failed")
        return web.Response(status=503, text="retry")
    if processed:
        _schedule_demo_prewarm(
            platform="vk",
            external_user_id=extracted["external_user_id"],
            normalized_text=normalized_text,
        )
    else:
        log.info("VK webhook duplicate skipped")
    return web.Response(text="ok")


_MAX_PROCESSABLE_UPDATE_TYPES = {
    "",
    "message_created",
    "message_callback",
    "bot_started",
    "bot_start",
    "chat_started",
    "conversation_started",
    "button_callback",
    "callback_query",
}


async def max_webhook(request: web.Request) -> web.Response:
    body = await request.text()
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        log.warning("MAX webhook rejected invalid json")
        return web.Response(status=400, text="invalid json")
    if not isinstance(payload, dict):
        log.warning("MAX webhook rejected non-object json")
        return web.Response(status=400, text="bad payload")
    if not _max_secret_ok(request, payload):
        log.warning("MAX webhook rejected: bad or missing secret")
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)

    update_type = (
        payload.get("update_type") or payload.get("type") or payload.get("event_type") or ""
    ).strip()
    if update_type not in _MAX_PROCESSABLE_UPDATE_TYPES:
        log.info("MAX webhook ignored: update_type=%r keys=%s", update_type, sorted(payload.keys()))
        return web.json_response({"ok": True})

    extracted = extract_max_message(payload)
    if not extracted:
        message = payload.get("message") or {}
        body_payload = message.get("body") if isinstance(message, dict) else None
        log.warning(
            "MAX webhook extraction failed: update_type=%r keys=%s message_keys=%s body_type=%s",
            update_type,
            sorted(payload.keys()),
            sorted(message.keys()) if isinstance(message, dict) else [],
            type(body_payload).__name__,
        )
        return web.json_response({"ok": True})

    event_key = max_event_key(payload)
    normalized_text = _entry_start_text(_max_score_route_text(payload) or extracted["text"])
    try:
        processed, _, _ = await asyncio.to_thread(
            _process_and_persist,
            platform="max",
            event_key=event_key,
            payload=payload,
            extracted=extracted,
            normalized_text=normalized_text,
            event_type=update_type,
        )
    except (_InboundInFlight, InboundClaimRetired):
        return web.json_response({"ok": False, "error": "retry"}, status=503)
    except (RuntimeError, OSError, ValueError, TypeError, KeyError):
        log.exception("MAX webhook processing failed")
        return web.json_response({"ok": False, "error": "retry"}, status=503)
    if processed:
        _schedule_demo_prewarm(
            platform="max",
            external_user_id=extracted["external_user_id"],
            normalized_text=normalized_text,
        )
    else:
        log.info("MAX webhook duplicate skipped: update_type=%r", update_type)
    return web.json_response({"ok": True})
