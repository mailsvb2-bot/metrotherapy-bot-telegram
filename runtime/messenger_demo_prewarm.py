from __future__ import annotations

import asyncio
import logging
import time

from core.candidate_access import require_candidate_actor
from runtime.messenger_max_sender import MaxBotSender
from runtime.messenger_transport_errors import MessengerTransportError
from runtime.messenger_vk_sender import VkBotSender
from services.audio_guard import pick_demo_file
from services.messenger.max_audio import ensure_max_opus_file, ensure_vk_opus_file

log = logging.getLogger(__name__)

_INFLIGHT: set[tuple[str, str, str]] = set()


def _kind_for_action(action: str) -> str | None:
    normalized = str(action or "").strip().lower()
    if normalized == "demo_work":
        return "work"
    if normalized == "demo_home":
        return "home"
    return None


async def prewarm_selected_demo_media(
    *,
    platform: str,
    external_user_id: str,
    action: str,
) -> bool:
    """Warm the selected demo provider token without sending a user message.

    This is latency-only optimization. Provider/token/cache failure is logged and
    the canonical send path remains authoritative when the user submits PRE score.
    """

    kind = _kind_for_action(action)
    normalized_platform = str(platform or "").strip().lower()
    if kind is None or normalized_platform not in {"vk", "max"}:
        return False

    require_candidate_actor(normalized_platform, external_user_id)
    source = pick_demo_file(kind)
    if source is None or not source.exists() or not source.is_file():
        log.warning(
            "messenger_demo_prewarm skipped platform=%s kind=%s reason=source_missing",
            normalized_platform,
            kind,
        )
        return False

    key = (normalized_platform, kind, str(source.resolve()))
    if key in _INFLIGHT:
        return False
    _INFLIGHT.add(key)
    started = time.perf_counter()
    try:
        if normalized_platform == "vk":
            prepared = await asyncio.to_thread(ensure_vk_opus_file, source)
            await VkBotSender().prewarm_audio_file(str(external_user_id), prepared)
        else:
            prepared = await asyncio.to_thread(ensure_max_opus_file, source)
            await MaxBotSender().prewarm_audio_file(prepared, external_user_id=str(external_user_id))
    except (
        MessengerTransportError,
        RuntimeError,
        OSError,
        ValueError,
        TypeError,
    ):
        log.exception(
            "messenger_demo_prewarm failed platform=%s kind=%s",
            normalized_platform,
            kind,
        )
        return False
    finally:
        _INFLIGHT.discard(key)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    log.info(
        "messenger_demo_prewarm completed platform=%s kind=%s elapsed_ms=%s",
        normalized_platform,
        kind,
        elapsed_ms,
    )
    return True


__all__ = ["prewarm_selected_demo_media"]
