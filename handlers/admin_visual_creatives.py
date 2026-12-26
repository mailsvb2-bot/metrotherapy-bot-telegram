from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from secrets import token_hex
from time import time
from typing import Any
from html import escape

from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit, safe_edit_admin

from services.admin import (
    can_use_scoped_admin_permission,
    is_superadmin,
    staff_roles,
)
from services.admin_permissions import VISUAL_CREATIVE_PERMISSION
from services.growth_apply_gateway import (
    GrowthApplyGatewayUnavailable, create_campaign_change, list_creative_attachment_campaigns,
    preview_image_attachment, preview_video_attachment, require_campaign_operator,
)
from services.growth_yandex_campaigns import DIRECT_VIDEO_SEARCH_NOTE, CampaignUnconfirmed, bounded_int
from services.metrotherapy_creative_studio import (
    MetrotherapyStudioVariant,
    build_metrotherapy_studio_variants,
    submit_metrotherapy_studio_variant,
)
from services.metrotherapy_visual_creatives import (
    create_metrotherapy_visual,
    materialize_metrotherapy_visual,
    poll_metrotherapy_visual,
    visual_wait_seconds,
)
from services.visual_creative_capability import (
    visual_creative_configuration_snapshot,
    visual_creative_country_code,
    visual_creative_enabled,
    visual_creative_studio_enabled,
)
from services.visual_creative_gateway import VisualCreativeGatewayError
from services.visual_creative_render_gateway import download_render_asset

router = Router()
log = logging.getLogger(__name__)

_VISUAL_CREATIVE_ROLES = frozenset({"admin", "marketing"})
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_STUDIO_LABELS = {
    "night_city": "Ночной город и отражения",
    "nature_breath": "Природа, воздух и пространство",
    "warm_human": "Тёплая человеческая сцена",
}


def _uid(message: Message) -> int | None:
    return int(message.from_user.id) if message.from_user is not None else None


def _chat_id(message: Message) -> int:
    return int(message.chat.id)


def _command_payload(message: Message) -> str:
    text = str(message.text or "")
    return text.split(maxsplit=1)[1].strip() if " " in text else ""


def _can_use_visual_creatives(user_id: int) -> bool:
    """Authorize the enabled marketing capability without widening staff access."""

    if not visual_creative_enabled():
        return False
    uid = int(user_id)
    if is_superadmin(uid):
        return True
    if not (staff_roles(uid) & _VISUAL_CREATIVE_ROLES):
        return False
    return can_use_scoped_admin_permission(uid, VISUAL_CREATIVE_PERMISSION)


def _can_use_creative_studio(user_id: int) -> bool:
    return bool(visual_creative_studio_enabled() and _can_use_visual_creatives(user_id))


async def open_panel(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx, _log) -> bool:
    status = visual_creative_configuration_snapshot()
    lines = ["🎨 Visual Creative Engine", ""]
    if not status["visual_creative_enabled"]:
        lines.append("Генерация отключена. Для включения обратитесь к администратору.")
    elif not status["visual_creative_ready"]:
        lines.append("Генерация включена, но подключение не настроено. Обратитесь к администратору.")
    else:
        lines.extend((
            "/creative_image — создать изображение по описанию",
            "/creative_video — создать видео по описанию",
            "/creative_status — проверить готовность по номеру задачи",
            "/creative_attach ID_КАМПАНИИ ID_ОБЪЯВЛЕНИЯ ID_ЗАДАЧИ — оформить прикрепление готового изображения в Директе",
            "/creative_attach_video ID_КАМПАНИИ ID_ОБЪЯВЛЕНИЯ ID_ВИДЕО — оформить прикрепление подготовленного в Директе видео",
        ))
        if status["visual_creative_studio_enabled"]:
            lines.extend((
                "/creative_concepts — подобрать варианты по идее",
                "/creative_pack — создать материал из выбранного варианта",
                "Актуальная цена на макете: [[price:practice_start_7:rub]] или [[price:practice_start_7:xtr]].",
                "Коды пакетов: Панель → Тарифы. Готовые и опубликованные материалы не обновляются автоматически.",
            ))
    await safe_edit_admin(cb, state, "\n".join(lines))
    return True


def _parse_pack_payload(raw: str) -> tuple[str, int, str]:
    parts = str(raw or "").strip().split(maxsplit=2)
    if len(parts) != 3:
        raise ValueError("creative_pack_payload_required")
    kind = parts[0].strip().lower()
    if kind not in {"image", "video"}:
        raise ValueError("creative_pack_kind_invalid")
    try:
        index = int(parts[1])
    except ValueError as exc:
        raise ValueError("creative_pack_variant_invalid") from exc
    if index not in {1, 2, 3}:
        raise ValueError("creative_pack_variant_invalid")
    concept = " ".join(parts[2].split())
    if not concept:
        raise ValueError("creative_pack_concept_required")
    return kind, index, concept


def _idempotency_key(message: Message, *, user_id: int, kind: str) -> str:
    """Build a stable request key unique across Telegram chats.

    Telegram message identifiers are unique only within a chat. Including the
    chat id prevents two different staff conversations from colliding when they
    happen to reuse the same message id.
    """

    seed = f"{int(user_id)}|{_chat_id(message)}|{int(message.message_id)}|{str(kind)}"
    return "metro:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _remove_local_materialization(path: Path) -> None:
    """Remove the Telegram-side copy after upload; the gateway owns durable media."""

    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("Unable to remove materialized visual creative", extra={"path": str(path)})


_DIRECT_IMAGE_PREFIX = VISUAL_CREATIVE_PERMISSION + ":image:"
_DIRECT_IMAGE_KEY = "admin_direct_image"


def _image_button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=_DIRECT_IMAGE_PREFIX + action)


def _asset_digest(path: Path, *, kind: str) -> str | None:
    from services.metrotherapy_visual_creatives import DIRECT_VIDEO_MAX_BYTES
    limit = DIRECT_VIDEO_MAX_BYTES if kind == "video" else 6 * 1024 * 1024
    with path.open("rb") as stream:
        asset = stream.read(limit + 1)
    return hashlib.sha256(asset).hexdigest() if 0 < len(asset) <= limit else None


async def _offer_direct_asset(
    message: Message, state: FSMContext, job_id: str, path: Path, *, kind: str = "image",
    rendered_image: dict[str, Any] | None = None, rendered_video: dict[str, Any] | None = None,
) -> None:
    uid = _uid(message)
    if uid is None or message.chat.type != "private" or not _JOB_ID_RE.fullmatch(job_id):
        return
    if await state.get_state() is not None:
        return
    try:
        await asyncio.to_thread(require_campaign_operator, uid, "creative_upload_video" if kind == "video" else "creative_attach")
        digest = await asyncio.to_thread(_asset_digest, path, kind=kind)
    except (PermissionError, OSError):
        return
    if not digest or await state.get_state() is not None:
        return
    token = token_hex(6)
    await state.update_data({_DIRECT_IMAGE_KEY: {
        "token": token, "actor": uid, "chat": _chat_id(message), "expires": time() + 300,
        "job": job_id, "digest": digest, "kind": kind, "rendered_image": rendered_image, "rendered_video": rendered_video,
    }})
    prompt = ("Это видео можно согласовать для загрузки в Директ. Прикрепление к черновику — отдельная заявка."
              if kind == "video" else "Этот готовый макет можно добавить к выключенному черновику Директа."
              if rendered_image is not None else "Изображение можно добавить к выключенному черновику Директа.")
    await message.answer(prompt,
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                             [_image_button("Выбрать черновик", f"{token}:list:0")],
                         ]))


async def direct_image_callback(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    try:
        message = cb.message
        if not isinstance(message, Message) or message.chat.type != "private":
            raise ValueError("Заявка на креатив доступна только в личном чате.")
        if not await asyncio.to_thread(_can_use_visual_creatives, ctx.uid):
            raise PermissionError("Нет доступа к студии изображений.")
        await asyncio.to_thread(require_campaign_operator, ctx.uid, "creative_attach")
        token, action, value = (cb.data or "").removeprefix(_DIRECT_IMAGE_PREFIX).split(":", 2)
        flow = (await state.get_data()).get(_DIRECT_IMAGE_KEY)
        current_state = await state.get_state()
        if (not isinstance(flow, dict) or flow["token"] != token or flow["expires"] <= time()
                or flow["actor"] != ctx.uid or flow["chat"] != message.chat.id
                or current_state is not None):
            raise ValueError("Форма устарела. Снова откройте готовое изображение.")
        video = flow.get("kind") == "video"
        rows: list[list[InlineKeyboardButton]] = []
        if action == "list" and value.isascii() and value.isdigit() and len(value) <= 4:
            offset = int(value)
            choices, more = await asyncio.to_thread(list_creative_attachment_campaigns, actor=ctx.uid, offset=offset)
            if await state.get_state() is not None or (await state.get_data()).get(_DIRECT_IMAGE_KEY) != flow:
                raise ValueError("Форма уже изменилась. Снова откройте готовое изображение.")
            next_token = token_hex(6)
            rows = [[_image_button(f"{name or 'Без названия'} · #{cid}", f"{next_token}:pick:{cid}")]
                    for cid, name in choices]
            nav = [_image_button("← Назад", f"{next_token}:list:{offset - 8}")] if offset else []
            if more:
                nav.append(_image_button("Далее →", f"{next_token}:list:{offset + 8}"))
            if nav:
                rows.append(nav)
            await state.update_data({_DIRECT_IMAGE_KEY: {**flow, "token": next_token, "draft": None,
                                                          "choices": [cid for cid, _ in choices]}})
            text = ("Выберите выключенный черновик без видео." if video else
                    "Выберите кампанию. Принимаются только выключенные черновики без изображения.")
            token = next_token
        elif action == "pick":
            cid = bounded_int(value)
            if cid not in flow.get("choices", ()):
                raise ValueError("Сначала выберите кампанию из списка.")
            draft = await asyncio.to_thread(preview_video_attachment if video else preview_image_attachment, actor=ctx.uid, campaign_id=cid)
            if await state.get_state() is not None or (await state.get_data()).get(_DIRECT_IMAGE_KEY) != flow:
                raise ValueError("Форма уже изменилась. Снова откройте готовое изображение.")
            next_token = token_hex(6)
            await state.update_data({_DIRECT_IMAGE_KEY: {**flow, "token": next_token, "draft": draft}})
            rows = [[_image_button("Подать заявку", f"{next_token}:send:")]]
            text = (f"Кампания: {escape(draft['campaign_name'] or 'Без названия')} · #{cid}\n"
                    f"Черновик объявления #{draft['ad_id']}.\n"
                    + ("Загрузка видео в кабинет потребует согласования и отдельного исполнения. "
                       "После обработки видеоролика создайте отдельную заявку на прикрепление."
                       if video else "Выбранное изображение будет прикреплено только после согласования и отдельного исполнения."))
            token = next_token
        elif action == "send" and flow.get("draft"):
            draft = flow["draft"]
            reference_key = "rendered_video" if video else "rendered_image"
            review_key = "reviewed_video" if video else "reviewed_image"
            source = {reference_key: flow[reference_key]} if flow.get(reference_key) is not None else {}
            row = await asyncio.to_thread(
                create_campaign_change, action="creative_upload_video" if video else "creative_attach",
                actor=ctx.uid, campaign_id=draft["campaign_id"],
                ad_id=draft["ad_id"], creative_job_id=flow["job"],
                submission_id=f"ui-{'video-upload' if video else 'image'}:{token}",
                **{review_key: {**draft, "creative_sha256": flow["digest"]}}, **source,
            )
            if (await state.get_data()).get(_DIRECT_IMAGE_KEY) == flow:
                await state.update_data({_DIRECT_IMAGE_KEY: None})
            text = f"Заявка #{row['id']} передана на согласование. " + ("Видео не загружено в Директ." if video else "Изображение не отправлено в Директ.")
            token = ""
        elif action == "cancel":
            await state.update_data({_DIRECT_IMAGE_KEY: None})
            text = "Отменено. Заявка не создана."
            token = ""
        else:
            raise ValueError("Сначала выберите черновик.")
        if token:
            rows.append([_image_button("Отмена", f"{token}:cancel:")])
        await safe_edit(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
        await safe_answer_callback(cb)
    except (PermissionError, ValueError, CampaignUnconfirmed) as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
    except GrowthApplyGatewayUnavailable:
        await safe_answer_callback(cb, "Не удалось записать заявку. Проверьте список.", show_alert=True)
    return True


async def _send_job(message: Message, job, state: FSMContext | None = None) -> None:
    if job.status == "succeeded" and job.asset_ready:
        try:
            path = await asyncio.to_thread(materialize_metrotherapy_visual, job)
        except VisualCreativeGatewayError:
            log.exception(
                "Visual creative materialization failed",
                extra={"job_id": getattr(job, "id", ""), "kind": getattr(job, "kind", "")},
            )
            await message.answer("Креатив создан, но файл безопасно получить не удалось.")
            return

        caption = f"Готово · {job.provider} · {job.model or 'default'}\nЗадача: {job.id}"
        try:
            if job.kind == "video":
                await message.answer_video(FSInputFile(path), caption=caption)
                if state is not None:
                    await _offer_direct_asset(message, state, job.id, path, kind="video")
            else:
                await message.answer_photo(FSInputFile(path), caption=caption)
                if state is not None:
                    await _offer_direct_asset(message, state, job.id, path)
        finally:
            await asyncio.to_thread(_remove_local_materialization, path)
        return

    if job.status in {"queued", "running"}:
        await message.answer("Креатив ещё генерируется. Проверьте: " + f"/creative_status {job.id}")
        return

    await message.answer(f"Не удалось создать креатив: {job.error_code or 'provider_failed'}")


async def _send_render_pack(
    message: Message, pack, *, variant_id: str,
    state: FSMContext | None = None, variant: MetrotherapyStudioVariant | None = None,
) -> None:
    preferred = ("story", "feed", "square", "landscape")
    ready = {
        str(asset.format_id): asset
        for asset in tuple(getattr(pack, "assets", ()) or ())
        if bool(getattr(asset, "asset_ready", False))
    }
    selected = next((name for name in preferred if name in ready), None)
    if selected is None:
        await message.answer("Render pack создан, но готового preview-файла нет.")
        return

    try:
        path = await asyncio.to_thread(download_render_asset, pack, selected)
    except VisualCreativeGatewayError:
        log.exception(
            "Creative studio render materialization failed",
            extra={"pack_id": getattr(pack, "id", ""), "variant_id": variant_id},
        )
        await message.answer("Вариант создан, но preview-файл безопасно получить не удалось.")
        return

    try:
        caption = f"Creative Studio · {selected} · {variant_id}"
        asset = ready[selected]
        video = str(getattr(asset, "kind", "")) == "video"
        if video:
            await message.answer_video(FSInputFile(path), caption=caption)
        else:
            await message.answer_photo(FSInputFile(path), caption=caption)
        if state is not None and variant is not None and _can_use_visual_creatives(_uid(message) or 0):
            body = variant.composition.get("body")
            reference = {
                "pack_id": pack.id, "format_id": selected, "mime_type": asset.mime_type, "sha256": asset.sha256,
                **({"price": {"concept": variant.concept, "body": body}} if variant.generation_id is not None else {}),
            }
            if video:
                await _offer_direct_asset(message, state, pack.source_job_id, path, kind="video", rendered_video=reference)
            else:
                await _offer_direct_asset(message, state, pack.source_job_id, path, rendered_image=reference)
    finally:
        await asyncio.to_thread(_remove_local_materialization, path)


async def _generate(message: Message, *, kind: str, state: FSMContext | None = None) -> None:
    uid = _uid(message)
    if uid is None or not _can_use_visual_creatives(uid):
        await message.answer("Недоступно.")
        return

    concept = _command_payload(message)
    if not concept:
        await message.answer(f"Использование: /creative_{kind} <описание рекламного визуала>")
        return

    try:
        job = await asyncio.to_thread(
            create_metrotherapy_visual,
            concept=concept,
            kind=kind,
            scope_id=f"staff:{uid}",
            idempotency_key=_idempotency_key(message, user_id=uid, kind=kind),
            country_code=visual_creative_country_code(),
            wait_seconds=visual_wait_seconds(),
        )
    except VisualCreativeGatewayError:
        log.exception("Visual creative submission failed", extra={"staff_user_id": uid, "kind": kind})
        await message.answer("Не удалось запустить генерацию. Проверьте Visual Creative Gateway.")
        return

    await _send_job(message, job, state)


@router.message(Command("creative_image"))
async def creative_image(message: Message, state: FSMContext | None = None) -> None:
    await _generate(message, kind="image", state=state)


@router.message(Command("creative_video"))
async def creative_video(message: Message) -> None:
    await _generate(message, kind="video")


@router.message(Command("creative_status"))
async def creative_status(message: Message, state: FSMContext | None = None) -> None:
    uid = _uid(message)
    if uid is None or not _can_use_visual_creatives(uid):
        await message.answer("Недоступно.")
        return

    job_id = _command_payload(message)
    if not _JOB_ID_RE.fullmatch(job_id):
        await message.answer("Использование: /creative_status <job_id>")
        return

    try:
        job = await asyncio.to_thread(
            poll_metrotherapy_visual,
            job_id=job_id,
            scope_id=f"staff:{uid}",
        )
    except VisualCreativeGatewayError:
        log.exception("Visual creative status check failed", extra={"staff_user_id": uid})
        await message.answer("Не удалось проверить статус креатива.")
        return

    await _send_job(message, job, state)


@router.message(Command("creative_attach"))
async def creative_attach(message: Message) -> None:
    from services.growth_apply_gateway import create_campaign_change
    from services.growth_yandex_campaigns import bounded_int

    uid = _uid(message)
    if uid is None or message.chat.type != "private":
        return
    if not _can_use_visual_creatives(uid):
        await message.answer("Недоступно.")
        return
    parts = _command_payload(message).split()
    if len(parts) != 3:
        await message.answer("Использование: /creative_attach ID_КАМПАНИИ ID_ОБЪЯВЛЕНИЯ ID_ЗАДАЧИ")
        return
    try:
        row = await asyncio.to_thread(
            create_campaign_change, action="creative_attach", campaign_id=bounded_int(parts[0]), actor=uid,
            submission_id=f"creative:{message.message_id}", ad_id=bounded_int(parts[1]), creative_job_id=parts[2],
        )
    except (PermissionError, ValueError) as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"Заявка #{row['id']} на прикрепление. Изображение не отправлено в Директ.")


@router.message(Command("creative_attach_video"))
async def creative_attach_video(message: Message) -> None:
    from services.growth_apply_gateway import create_campaign_change
    from services.growth_yandex_campaigns import CampaignUnconfirmed, bounded_int

    uid = _uid(message)
    if uid is None or message.chat.type != "private":
        return
    if not _can_use_visual_creatives(uid):
        await message.answer("Недоступно.")
        return
    parts = _command_payload(message).split()
    if len(parts) != 3:
        await message.answer("Использование: /creative_attach_video ID_КАМПАНИИ ID_ОБЪЯВЛЕНИЯ ID_ГОТОВОГО_ВИДЕО_ДИРЕКТА")
        return
    try:
        row = await asyncio.to_thread(
            create_campaign_change, action="creative_attach", campaign_id=bounded_int(parts[0]), actor=uid,
            submission_id=f"creative-video:{message.message_id}", ad_id=bounded_int(parts[1]), video_id=parts[2],
        )
    except (PermissionError, ValueError, CampaignUnconfirmed) as exc:
        await message.answer(str(exc))
        return
    await message.answer(f"Заявка #{row['id']} на прикрепление видео. Объявление не менялось.\n{DIRECT_VIDEO_SEARCH_NOTE}")


@router.message(Command("creative_concepts"))
async def creative_concepts(message: Message) -> None:
    uid = _uid(message)
    if uid is None or not _can_use_creative_studio(uid):
        await message.answer("Недоступно.")
        return

    concept = _command_payload(message)
    if not concept:
        await message.answer("Использование: /creative_concepts <идея рекламного материала>")
        return

    try:
        variants = build_metrotherapy_studio_variants(
            concept,
            kind="image",
            country_code=visual_creative_country_code(),
        )
    except ValueError:
        await message.answer("Не удалось безопасно подготовить концепции.")
        return

    lines = ["Creative Studio подготовил 3 направления без платной AI-генерации:"]
    for index, variant in enumerate(variants, start=1):
        label = _STUDIO_LABELS.get(str(variant.angle_id), str(variant.angle_id))
        lines.append(f"{index}. {label}")
    lines.extend(
        [
            "",
            "Запустить выбранный вариант:",
            "/creative_pack image 1 <та же идея>",
            "или /creative_pack video 1 <та же идея>",
            "",
            "AI вызывается только после выбора варианта.",
        ]
    )
    await message.answer("\n".join(lines))


@router.message(Command("creative_pack"))
async def creative_pack(message: Message, state: FSMContext | None = None) -> None:
    uid = _uid(message)
    if uid is None or not _can_use_creative_studio(uid):
        await message.answer("Недоступно.")
        return

    try:
        kind, index, concept = _parse_pack_payload(_command_payload(message))
        variants = build_metrotherapy_studio_variants(
            concept,
            kind=kind,
            country_code=visual_creative_country_code(),
        )
        variant = variants[index - 1]
        job, pack = await asyncio.to_thread(
            submit_metrotherapy_studio_variant,
            variant,
            staff_user_id=uid,
            wait_seconds=visual_wait_seconds(),
        )
    except (IndexError, TypeError, ValueError):
        await message.answer(
            "Использование: /creative_pack image|video 1|2|3 <идея>. "
            "Опасные лечебные/принуждающие обещания блокируются до AI-вызова."
        )
        return
    except VisualCreativeGatewayError:
        log.exception("Creative studio submission failed", extra={"staff_user_id": uid})
        await message.answer("Не удалось запустить Creative Studio. Проверьте Visual Creative Gateway.")
        return

    if pack is not None:
        pack_status = str(getattr(pack, "status", ""))
        if pack_status == "succeeded":
            if state is None:
                await _send_render_pack(message, pack, variant_id=variant.variant_id)
            else:
                await _send_render_pack(message, pack, variant_id=variant.variant_id, state=state, variant=variant)
            return
        if pack_status == "running":
            await message.answer(
                "Исходный визуал готов, render pack ещё формируется. "
                "Повторите ту же команду позже — idempotency не создаст второй render pack."
            )
            return
        if pack_status == "failed":
            error_code = str(getattr(pack, "error_code", "") or "render_failed")
            await message.answer(f"Исходный визуал готов, но render pack не создан: {error_code}")
            return

    if job.status in {"queued", "running"}:
        await message.answer(
            "Выбранный вариант ещё генерируется. Повторите ту же команду позже — "
            "idempotency не создаст вторую платную генерацию."
        )
        return
    if job.status == "succeeded":
        await message.answer("Исходный визуал готов, но render pack пока не сформирован.")
        return
    await message.answer(f"Не удалось создать вариант: {job.error_code or 'provider_failed'}")
