from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from services.chart_renderer import AdImageValidationError, validate_ad_image

from services.visual_creative_gateway import (
    VisualCreativeBrief,
    VisualCreativeGatewayError,
    VisualCreativeJob,
    download_visual,
    poll_visual,
    submit_visual,
)


log = logging.getLogger(__name__)


def build_metrotherapy_visual_brief(*, concept: str, kind: str, country_code: str = "", preferred_provider: str = "") -> VisualCreativeBrief:
    visual_kind = str(kind or "image").strip().lower()
    if visual_kind not in {"image", "video"}:
        raise ValueError("kind must be image or video")
    motion = (
        "Cinematic eight-second vertical sequence, slow smooth motion, calm final frame and clean copy space."
        if visual_kind == "video"
        else "Premium vertical advertising key visual with depth, atmospheric light and clean copy space."
    )
    prompt = (
        f"Metrotherapy advertising creative. Concept: {str(concept or '').strip()}. {motion} "
        "Mood: calm, immersive, contemporary, emotionally warm and non-clinical. "
        "No medical procedure, diagnosis, coercion, hypnosis-control cliché, miraculous transformation, guaranteed treatment outcome or frightening imagery. "
        "Prefer sensory metaphors: rain, city lights, metro motion, forest, sea, night reflections, breath-like movement and human-scale environments. "
        "Do not bake readable advertising text into pixels; typography is a separate production step."
    )
    return VisualCreativeBrief(
        kind=visual_kind,
        prompt=prompt,
        country_code=str(country_code or ""),
        preferred_provider=str(preferred_provider or ""),
        aspect_ratio="4:5" if visual_kind == "image" else "9:16",
        duration_seconds=8,
        brand_context="Metrotherapy: atmospheric, elegant, safe and non-clinical.",
    )


def visual_wait_seconds() -> int:
    raw = str(os.getenv("VISUAL_TELEGRAM_WAIT_SECONDS", "20") or "20").strip()
    try:
        value = int(raw)
    except ValueError:
        return 20
    return max(0, min(value, 60))


def create_metrotherapy_visual(*, concept: str, kind: str, scope_id: str, idempotency_key: str, country_code: str = "", preferred_provider: str = "", wait_seconds: int = 20) -> VisualCreativeJob:
    return submit_visual(
        build_metrotherapy_visual_brief(
            concept=concept,
            kind=kind,
            country_code=country_code,
            preferred_provider=preferred_provider,
        ),
        scope_id=scope_id,
        idempotency_key=idempotency_key,
        wait_seconds=max(0, min(int(wait_seconds or 0), 60)),
    )


def poll_metrotherapy_visual(*, job_id: str, scope_id: str) -> VisualCreativeJob:
    return poll_visual(job_id, scope_id=scope_id)


def materialize_metrotherapy_visual(job: VisualCreativeJob):
    return download_visual(job)


def read_metrotherapy_ad_image(*, job_id: str, staff_id: int) -> bytes:
    """Load an already generated image from the existing per-staff creative owner."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ValueError("Некорректный номер креатива.")
    try:
        job = poll_metrotherapy_visual(job_id=job_id, scope_id=f"staff:{staff_id}")
        if job.kind != "image" or job.status != "succeeded" or not job.asset_ready:
            raise ValueError("Нужно готовое изображение из вашей студии креативов.")
        path = materialize_metrotherapy_visual(job)
    except VisualCreativeGatewayError as exc:
        raise ValueError("Изображение недоступно в вашей студии креативов.") from exc
    try:
        return _validated_ad_image(path)
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("Unable to remove temporary ad image")


def _validated_ad_image(path: Path) -> bytes:
    try:
        with path.open("rb") as stream:
            data = stream.read(6 * 1024 * 1024 + 1)
        validate_ad_image(data)
        return data
    except AdImageValidationError as exc:
        reason = str(exc)
        messages = {
            "too_large": "Изображение больше 6 МБ.",
            "dimensions": "Нужен один кадр JPEG или PNG: от 450 до 5000 пикселей по каждой стороне.",
            "validator_unavailable": "Проверка изображения временно недоступна. Повторите позже.",
        }
        raise ValueError(messages.get(reason, "Нужно неповреждённое изображение JPEG или PNG.")) from exc
    except OSError as exc:
        raise ValueError("Нужно неповреждённое изображение JPEG или PNG.") from exc


__all__ = [
    "build_metrotherapy_visual_brief",
    "create_metrotherapy_visual",
    "materialize_metrotherapy_visual",
    "poll_metrotherapy_visual",
    "read_metrotherapy_ad_image",
    "visual_wait_seconds",
]
