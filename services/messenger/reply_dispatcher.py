from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from runtime.messenger_senders import MaxBotSender, VkBotSender, MessengerTransportError
from runtime import messenger_max_ui as max_ui
from runtime.messenger_vk_ui import (
    vk_demo_kind_keyboard_json,
    vk_score_scale_keyboard_json,
    vk_weather_city_keyboard_json,
    vk_weather_keyboard_json,
    with_vk_keyboard,
    keyboard_for_reply_kind,
)
from services.events import log_event, log_runtime_event
from services.messenger.audio_delivery import send_next_audio_to_user, send_replay_audio_to_user
from services.messenger.audio_progress import confirm_pending_audio_delivery
from services.messenger.media_assets import media_delivery_phase
from services.messenger.outbound import SenderRegistry, UnsupportedMessengerDelivery
from services.messenger.package_payment_ui import package_payment_text
from services.chart_renderer import ChartRenderError
from services.messenger.progress_charts import build_vk_mood_progress_chart_snapshot, chart_tempfile_path
from services.messenger.text_ui import MessengerReply
from services.mood_text_flow import (
    complete_pre_score_and_send,
    complete_post_score_and_send_next,
    find_pending_post_session_id,
)
from services.privacy_export_links import issue_privacy_export_url, privacy_export_ttl_minutes
from services.trial_conversion_flow import plan_trial_conversion_after_outcome
from services.weather import get_weather_text_async, set_city

log = logging.getLogger(__name__)


SCORE_SCALE_MARKERS = (
    "шкала оценки",
    "шкала состояния",
    "оцените состояние",
    "оцените своё состояние",
    "оцените свое состояние",
    "состояние после прослушивания",
    "состояние до практики",
)


def _vk_kwargs(platform: str, kwargs: dict[str, Any], canonical_user_id: int, text: str = "") -> dict[str, Any]:
    enriched = dict(kwargs)
    if text:
        enriched.setdefault("_text_for_keyboard", text)
    return with_vk_keyboard(platform, enriched, user_id=canonical_user_id)


def _looks_like_score_scale(text: str) -> bool:
    raw = str(text or "").casefold().replace("−", "-").replace("ё", "е")
    if "-10" not in raw or "10" not in raw:
        return False
    return any(marker in raw for marker in SCORE_SCALE_MARKERS)


def _canonical_payment_text(platform: str, canonical_user_id: int, external_user_id: str, text: str) -> str:
    """Upgrade legacy pay texts without rebuilding stateful gift-recipient flows."""
    stripped = str(text or "").lstrip()
    if stripped.partition("\n")[0].rstrip() in {"💳 Тарифы Метротерапии", "💳 Оплата доступа к Метротерапии", "💳 Тарифы"}:
        return package_payment_text(user_id=canonical_user_id, platform=platform, external_user_id=external_user_id)
    if stripped.startswith("🎁"):
        # Gift text is now stateful: command -> recipient prompt -> recipient-bound checkout links.
        # Rebuilding it here would lose recipient_hint and turn a ready checkout back into the prompt.
        return text
    return text


async def _send_progress_chart_file(
    *,
    platform: str,
    sender: Any,
    external_user_id: str,
    chart_path: Path,
    caption: str,
    canonical_user_id: int,
) -> None:
    if platform in {"vk", "max"} and hasattr(sender, "send_image_file"):
        await sender.send_image_file(
            external_user_id,
            chart_path,
            caption=caption,
            **_vk_kwargs(platform, {}, canonical_user_id, text=caption),
        )
        return

    if hasattr(sender, "send_document_file"):
        await sender.send_document_file(
            external_user_id,
            chart_path,
            caption=caption,
            **_vk_kwargs(platform, {}, canonical_user_id),
        )
        return

    raise UnsupportedMessengerDelivery(
        f"No document/image sender for progress chart on platform={platform}"
    )


async def _send_progress_chart_or_notice(
    *,
    platform: str,
    sender: Any,
    external_user_id: str,
    canonical_user_id: int,
    period: str = "all",
) -> None:
    try:
        with media_delivery_phase(platform, "progress_chart", "render"):
            chart = await asyncio.to_thread(
                build_vk_mood_progress_chart_snapshot, canonical_user_id, period=period
            )
    except (ChartRenderError, OSError):
        log.exception("%s progress chart render failed", platform.upper())
        await sender.send_text(
            external_user_id,
            "⚠️ Временно не удалось построить график. Попробуйте позже.",
            **_vk_kwargs(platform, {}, canonical_user_id),
        )
        return
    if chart is None:
        await sender.send_text(
            external_user_id,
            "📈 Пока недостаточно данных для графика. Пройдите цикл: шкала ДО → аудио → Прослушал → шкала ПОСЛЕ.",
            **_vk_kwargs(platform, {}, canonical_user_id),
        )
        return
    try:
        # A newer rating may replace the cache while the provider obtains
        # its upload URL. Send a private snapshot, not an evictable cache path.
        with chart_tempfile_path() as chart_path:
            await asyncio.to_thread(chart_path.write_bytes, chart.data)
            await _send_progress_chart_file(
                platform=platform,
                sender=sender,
                external_user_id=external_user_id,
                chart_path=chart_path,
                caption=chart.title,
                canonical_user_id=canonical_user_id,
            )
        log.info("%s progress chart sent: user_id=%s", platform.upper(), canonical_user_id)
    except (MessengerTransportError, UnsupportedMessengerDelivery, OSError):
        log.exception("%s progress chart send failed", platform.upper())
        await sender.send_text(
            external_user_id,
            "⚠️ График построен, но не удалось отправить его в этот мессенджер.",
            **_vk_kwargs(platform, {}, canonical_user_id),
        )


async def _send_mood_flow_result_notice(
    *,
    platform: str,
    sender: Any,
    external_user_id: str,
    canonical_user_id: int,
    message: str,
    prompt_done: bool = False,
) -> None:
    if not str(message or "").strip():
        return
    kwargs: dict[str, Any] = {}
    if prompt_done:
        if platform == "vk":
            keyboard_json = keyboard_for_reply_kind("post_audio") or keyboard_for_reply_kind("state_period")
            if keyboard_json is not None:
                kwargs["keyboard_json"] = keyboard_json
        elif platform == "max":
            attachment = max_ui.post_audio_attachment()
            if attachment is not None:
                kwargs["attachments"] = [attachment]
    await sender.send_text(
        external_user_id,
        message,
        **_vk_kwargs(platform, kwargs, canonical_user_id, text=message),
    )


async def _handle_pre_score_flow(
    *,
    platform: str,
    sender: Any,
    registry: SenderRegistry,
    external_user_id: str,
    canonical_user_id: int,
    score: int,
    session_id: int | None = None,
) -> None:
    try:
        result = await complete_pre_score_and_send(
            canonical_user_id,
            platform=platform,
            score=int(score),
            senders=registry,
            session_id=session_id,
        )
    except (MessengerTransportError, UnsupportedMessengerDelivery, OSError):
        log.exception("%s pre-score audio delivery failed", platform.upper())
        await sender.send_text(
            external_user_id,
            "⚠️ Оценку сохранил, но не смог отправить аудио. Напишите: continue",
            **_vk_kwargs(platform, {}, canonical_user_id),
        )
        return

    if not result.ok:
        await sender.send_text(external_user_id, result.message, **_vk_kwargs(platform, {}, canonical_user_id))
        return

    # Audio delivery is complete at this point. The post-audio notice/keyboard is
    # a separate UX surface and must never turn a successful native audio send
    # into native_audio_failed or a VK link fallback.
    if platform in {"vk", "max"}:
        try:
            await _send_mood_flow_result_notice(
                platform=platform,
                sender=sender,
                external_user_id=external_user_id,
                canonical_user_id=canonical_user_id,
                message=result.message,
                prompt_done=result.prompt_done,
            )
        except (MessengerTransportError, UnsupportedMessengerDelivery, RuntimeError, ValueError, TypeError, OSError):
            log.exception("%s post-audio notice failed after successful audio delivery", platform.upper())


async def _handle_post_score_flow(
    *,
    platform: str,
    sender: Any,
    registry: SenderRegistry,
    external_user_id: str,
    canonical_user_id: int,
    score: int,
    session_id: int | None = None,
) -> None:
    try:
        if session_id is None:
            session_id = await asyncio.to_thread(find_pending_post_session_id, canonical_user_id)
        result = await complete_post_score_and_send_next(
            canonical_user_id,
            platform=platform,
            score=int(score),
            senders=registry,
            session_id=session_id,
        )

        plan = None
        if result.ok and result.transport != "post_score_already_saved" and session_id is not None:
            plan = await asyncio.to_thread(
                plan_trial_conversion_after_outcome,
                canonical_user_id,
                session_id,
                platform=platform,
            )

        message = plan.message if plan is not None else result.message
        kwargs: dict[str, Any] = {}
        if platform == "vk":
            keyboard_kind = "post_actions" if plan is not None and plan.allow_paid_cta else "state_period"
            keyboard_json = keyboard_for_reply_kind(keyboard_kind)
            if keyboard_json is not None:
                kwargs["keyboard_json"] = keyboard_json
        elif platform == "max":
            attachment = (
                max_ui.post_actions_attachment()
                if plan is not None and plan.allow_paid_cta
                else max_ui.state_period_attachment()
            )
            if attachment is not None:
                kwargs["attachments"] = [attachment]

        await sender.send_text(
            external_user_id,
            message,
            **_vk_kwargs(platform, kwargs, canonical_user_id, text=message),
        )
        # Do not auto-build/upload progress chart after every post-score.
        # VK photo upload is intentionally available for explicit progress requests,
        # but doing it automatically makes the chat feel slow.
    except (MessengerTransportError, UnsupportedMessengerDelivery, OSError):
        log.exception("%s post-score flow failed", platform.upper())
        await sender.send_text(
            external_user_id,
            "⚠️ Оценку после прослушивания сохранил, но не смог завершить цикл. Напишите: progress",
            **_vk_kwargs(platform, {}, canonical_user_id),
        )


def _reply_requests_replay(reply: MessengerReply) -> tuple[bool, int | None]:
    meta = reply.meta or {}
    raw_replay = str(meta.get("replay") or "").strip().lower()
    requested = raw_replay in {"1", "true", "yes", "on"} or meta.get("replay_anchor") is not None
    anchor: int | None = None
    if meta.get("replay_anchor") is not None:
        try:
            anchor = int(str(meta.get("replay_anchor") or "").strip())
        except (TypeError, ValueError):
            anchor = None
    return requested, anchor


async def _send_privacy_export(
    *,
    platform: str,
    sender: Any,
    external_user_id: str,
    canonical_user_id: int,
) -> None:
    try:
        url = await asyncio.to_thread(
            issue_privacy_export_url,
            canonical_user_id,
            platform=platform,
        )
    except (RuntimeError, OSError, TypeError, ValueError):
        log.exception("%s one-time privacy export link failed", platform.upper())
        url = ""
    if not url:
        await sender.send_text(
            external_user_id,
            "⚠️ Безопасная выдача экспорта сейчас недоступна. Повторите позже или обратитесь в поддержку.",
            **_vk_kwargs(platform, {}, canonical_user_id),
        )
        return

    ttl = privacy_export_ttl_minutes()
    text = (
        "🔐 Одноразовая ссылка на экспорт Ваших данных:\n"
        f"{url}\n\n"
        f"Ссылка действует не более {ttl} минут и позволяет скачать архив один раз. "
        "Сначала откроется страница подтверждения; предпросмотр мессенджера не расходует ссылку. "
        "Архив сжат, но не зашифрован — храните его в защищённом месте."
    )
    await sender.send_text(
        external_user_id,
        text,
        **_vk_kwargs(platform, {}, canonical_user_id, text=text),
    )


def _confirmed_text_receipt(platform: str, result: Any) -> bool:
    """The provider accepted a concrete message; an empty HTTP success proves nothing."""
    if platform == "vk":
        return type(result) is int and result > 0
    if platform == "max" and isinstance(result, dict):
        body = result.get("body")
        mid = body.get("mid") if isinstance(body, dict) else None
        return isinstance(mid, str) and bool(mid.strip())
    return False


async def send_reply_bundle(
    platform: str,
    external_user_id: str,
    canonical_user_id: int,
    replies: list[MessengerReply],
    *, require_text_receipt: bool = False,
) -> None:
    registry = SenderRegistry(max=MaxBotSender(), vk=VkBotSender())
    sender = registry.get(platform)
    if sender is None:
        raise MessengerTransportError(f"No sender for {platform}")

    for reply in replies:
        if reply.kind == "text":
            if (reply.meta or {}).get("commercial_surface") == "advertising_funding":
                # Explicit staff surface: never rebuild as a listener checkout or
                # infer subscriber/audio keyboards from its text or cabinet URLs.
                from services.growth_funding_account import official_cabinet_links_in_report
                from services.growth_funding_requests import _actor
                from services.messenger.admin_growth_budget import _staff_actor
                from runtime.messenger_vk_ui import vk_funding_cabinet_keyboard_json

                # The durable inbound reply may run after an identity or role
                # changed. Recheck the same owner boundary before each page.
                if await asyncio.to_thread(_staff_actor, platform, external_user_id) != canonical_user_id:
                    raise PermissionError("administrative_funding_recipient_unverified")
                await asyncio.to_thread(_actor, canonical_user_id)
                links = official_cabinet_links_in_report(reply.text)
                kwargs = ({"keyboard_json": vk_funding_cabinet_keyboard_json(links)} if platform == "vk"
                          else {"attachments": [max_ui.funding_cabinet_attachment(links)] if links else []})
                if reply.text.strip():
                    receipt = await sender.send_text(external_user_id, reply.text, administrative_funding=True, **kwargs)
                    if require_text_receipt and not _confirmed_text_receipt(platform, receipt):
                        raise MessengerTransportError("administrative text receipt not confirmed", code="administrative_text_receipt_missing")
                continue
            text = _canonical_payment_text(platform, canonical_user_id, external_user_id, reply.text)
            if not str(text or "").strip():
                continue
            kwargs: dict[str, Any] = {}
            keyboard_kind = (reply.meta or {}).get("vk_keyboard") or (reply.meta or {}).get("keyboard")
            if platform == "vk":
                if keyboard_kind == "score_scale":
                    kwargs["keyboard_json"] = vk_score_scale_keyboard_json(
                        int((reply.meta or {}).get("session_id") or 0),
                        stage=str((reply.meta or {}).get("stage") or "pre"),
                    )
                elif keyboard_kind:
                    keyboard_json = keyboard_for_reply_kind(keyboard_kind, reply.meta or {})
                    if keyboard_json is not None:
                        kwargs["keyboard_json"] = keyboard_json
                elif _looks_like_score_scale(text):
                    kwargs["keyboard_json"] = vk_score_scale_keyboard_json()
            elif platform == "max":
                if keyboard_kind == "score_scale":
                    kwargs["attachments"] = [
                        max_ui.score_scale_attachment(
                            int((reply.meta or {}).get("session_id") or 0),
                            stage=str((reply.meta or {}).get("stage") or "pre"),
                        )
                    ]
                elif keyboard_kind:
                    attachment = max_ui.attachment_for_reply_kind(keyboard_kind, reply.meta or {})
                    if attachment is not None:
                        kwargs["attachments"] = [attachment]
            receipt = await sender.send_text(external_user_id, text, **_vk_kwargs(platform, kwargs, canonical_user_id, text=text))
            if require_text_receipt and not _confirmed_text_receipt(platform, receipt):
                raise MessengerTransportError("scheduled demo text receipt not confirmed", code="scheduled_demo_receipt_missing")
            if (reply.meta or {}).get("commercial_surface") == "package_checkout" and _confirmed_text_receipt(platform, receipt):
                # Transport accepted the canonical tariff surface, not a payment.
                # No recipient, price, URL or practice details enter telemetry.
                try:
                    for event_name in ("view_tariffs", "sub_menu_open"):
                        await asyncio.to_thread(log_runtime_event, canonical_user_id, event_type=event_name,
                                                source=platform, payload={"surface": "package_checkout"})
                except Exception as exc:  # validator: allow-wide-except
                    # Provider delivery already completed: optional telemetry
                    # failure must not trigger webhook retry or another send.
                    log.warning("Tariff telemetry unavailable: %s", type(exc).__name__)
            continue

        if reply.kind == "privacy_export":
            await _send_privacy_export(
                platform=platform,
                sender=sender,
                external_user_id=external_user_id,
                canonical_user_id=canonical_user_id,
            )
            continue

        if reply.kind == "next_audio":
            replay_requested, replay_anchor = _reply_requests_replay(reply)
            try:
                if replay_requested:
                    result = await send_replay_audio_to_user(
                        canonical_user_id,
                        senders=registry,
                        target_platform=platform,
                        fallback=platform,
                        anchor=replay_anchor,
                    )
                else:
                    result = await send_next_audio_to_user(
                        canonical_user_id,
                        senders=registry,
                        target_platform=platform,
                        fallback=platform,
                    )
                log.info(
                    "%s %s delivery result: user_id=%s transport=%s item=%s",
                    platform.upper(),
                    "replay_audio" if replay_requested else "next_audio",
                    canonical_user_id,
                    result.transport,
                    getattr(getattr(result, "item", None), "anchor", None),
                )
                if result.transport == "none":
                    await sender.send_text(external_user_id, result.message, **_vk_kwargs(platform, {}, canonical_user_id))
            except (MessengerTransportError, UnsupportedMessengerDelivery, OSError):
                log.exception("%s cross-channel audio delivery failed", platform.upper())
                await sender.send_text(
                    external_user_id,
                    "⚠️ Не удалось отправить следующее аудио в этот мессенджер. "
                    "Для MAX/ВКонтакте нужен публичный адрес MESSENGER_PUBLIC_BASE_URL, "
                    "чтобы бот мог присылать безопасную ссылку на следующий файл.",
                    **_vk_kwargs(platform, {}, canonical_user_id),
                )
            continue

        if reply.kind == "weather_show":
            txt = await get_weather_text_async(canonical_user_id, timeout_sec=2.0)
            await sender.send_text(
                external_user_id,
                txt + "\n\nМожно нажать «🏙 Изменить город» или отправить команду: город.",
                **_vk_kwargs(platform, {"keyboard_json": vk_weather_keyboard_json()} if platform == "vk" else {}, canonical_user_id),
            )
            continue

        if reply.kind == "weather_set_city":
            city = (reply.meta or {}).get("city", "").strip()
            txt = await asyncio.to_thread(set_city, canonical_user_id, city)
            await sender.send_text(
                external_user_id,
                txt,
                **_vk_kwargs(platform, {"keyboard_json": vk_weather_keyboard_json()} if platform == "vk" else {}, canonical_user_id),
            )
            continue

        if reply.kind == "progress_chart":
            await _send_progress_chart_or_notice(
                platform=platform,
                sender=sender,
                external_user_id=external_user_id,
                canonical_user_id=canonical_user_id,
                period=str((reply.meta or {}).get("period") or "all"),
            )
            continue

        if reply.kind in {"pre_score_result", "auto_pre_score"}:
            score = int((reply.meta or {}).get("score", "0") or 0)
            await _handle_pre_score_flow(
                platform=platform,
                sender=sender,
                registry=registry,
                external_user_id=external_user_id,
                canonical_user_id=canonical_user_id,
                score=score,
                session_id=(int((reply.meta or {})["session_id"]) if str((reply.meta or {}).get("session_id") or "").isdigit() and int((reply.meta or {})["session_id"]) > 0 else None),
            )
            continue

        if reply.kind in {"post_score_result", "auto_post_score"}:
            score = int((reply.meta or {}).get("score", "0") or 0)
            await _handle_post_score_flow(
                platform=platform,
                sender=sender,
                registry=registry,
                external_user_id=external_user_id,
                canonical_user_id=canonical_user_id,
                score=score,
                session_id=(int((reply.meta or {})["session_id"]) if str((reply.meta or {}).get("session_id") or "").isdigit() and int((reply.meta or {})["session_id"]) > 0 else None),
            )
            continue

        if reply.kind == "audio_confirmed_next":
            result = confirm_pending_audio_delivery(canonical_user_id, platform=platform)
            if result is None:
                await sender.send_text(
                    external_user_id,
                    "ℹ️ Сейчас нет аудио, ожидающего подтверждения.",
                    **_vk_kwargs(platform, {}, canonical_user_id),
                )
                continue
            await sender.send_text(
                external_user_id,
                f"✅ Подтвердил аудио №{result.anchor} — {result.title}.",
                **_vk_kwargs(platform, {}, canonical_user_id),
            )
            try:
                sent = await send_next_audio_to_user(
                    canonical_user_id,
                    senders=registry,
                    target_platform=platform,
                    fallback=platform,
                )
                if sent.transport == "none":
                    await sender.send_text(external_user_id, sent.message, **_vk_kwargs(platform, {}, canonical_user_id))
            except (MessengerTransportError, UnsupportedMessengerDelivery, OSError):
                log.exception("%s next audio after confirm failed", platform.upper())
                await sender.send_text(
                    external_user_id,
                    "⚠️ Подтверждение сохранено, но следующее аудио не отправилось. Напишите: continue",
                    **_vk_kwargs(platform, {}, canonical_user_id),
                )
            continue

        log_event(canonical_user_id, f"{platform}_unsupported_reply_kind", {"kind": reply.kind})
