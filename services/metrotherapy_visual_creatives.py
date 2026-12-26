from __future__ import annotations

import json
import hashlib
import logging
import math
import shutil
import subprocess  # nosec B404 - fixed local ffprobe command, no shell
from fractions import Fraction
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from services.chart_renderer import AdImageValidationError, validate_ad_image

from services.visual_creative_gateway import (
    VisualCreativeBrief,
    VisualCreativeGatewayError,
    VisualCreativeJob,
    download_visual,
    poll_visual,
    submit_visual,
)


from services.visual_creative_render_gateway import download_bound_asset, download_bound_image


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


def require_current_image_price(reference: object, *, media: str = "изображении") -> None:
    if reference is None:
        return
    if not isinstance(reference, dict):
        raise ValueError("Снимок изображения не подтверждён.")
    price = reference.get("price")
    if price is None:
        return
    if not isinstance(price, dict) or not isinstance(price.get("concept"), str):
        raise ValueError(f"Цена на {media} не подтверждена.")
    from services.practice_price_copy import resolve_practice_price_refs

    try:
        current, _ = resolve_practice_price_refs(price["concept"])
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Цена на {media} не подтверждена.") from exc
    if current != price.get("body"):
        raise ValueError("Тариф изменился после предпросмотра. Подготовьте новый вариант " + ("изображения." if media == "изображении" else "видео."))


def read_metrotherapy_ad_image(
    *, job_id: str, staff_id: int, rendered_image: dict[str, Any] | None = None,
) -> bytes:
    """Read the chosen original or exact composed asset from the studio owner."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ValueError("Некорректный номер креатива.")
    require_current_image_price(rendered_image)
    scope_id = f"staff:{staff_id}"
    try:
        if rendered_image is not None:
            with tempfile.TemporaryDirectory(prefix="metro-ad-preview-") as directory:
                path = download_bound_image(rendered_image, scope_id=scope_id, source_job_id=job_id, output_dir=directory)
                return _validated_ad_image(path)
        else:
            job = poll_metrotherapy_visual(job_id=job_id, scope_id=scope_id)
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



def inspect_owner_supplied_ad_image(path: Path, *, expected_mime: str) -> dict[str, Any]:
    """Reuse the bounded native image owner; return metadata, never persist media."""
    if expected_mime not in {"image/jpeg", "image/png"}:
        raise ValueError("Разрешены только файлы JPEG и PNG.")
    data = _validated_ad_image(path)
    actual_mime = ("image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else
                   "image/jpeg" if data.startswith(b"\xff\xd8\xff") else "")
    if actual_mime != expected_mime:
        raise ValueError("Содержимое файла не соответствует заявленному формату JPEG/PNG.")
    return {"mime_type": actual_mime, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# Direct supports up to 100 MB, but this bot deliberately limits a single
# binary upload to 20 MiB to avoid a large base64/JSON memory amplification.
DIRECT_VIDEO_MAX_BYTES = 20 * 1024 * 1024


def _validated_ad_video(path: Path) -> bytes:
    """Inspect actual MP4 tracks locally; never trust a filename/preview MIME."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ValueError("Файл видео недоступен.") from exc
    if not 0 < size <= DIRECT_VIDEO_MAX_BYTES:
        raise ValueError("Для Директа нужен MP4 не больше 20 МБ.")
    ffprobe = shutil.which(os.getenv("FFPROBE_BIN") or "ffprobe")
    if ffprobe is None:
        raise ValueError("Проверка видео недоступна: нужен ffprobe.")
    message = "Нужно готовое MP4/H.264: 5–60 секунд, 20–30 кадров/с, не меньше 360p; звук AAC стерео или без звука."
    try:
        # Fixed argv, local file only, no URLs, no user-specified flags.
        probe = subprocess.run(  # nosec B603
            [ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries",
             "stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels,bit_rate:format=duration,format_name",
             "-of", "json", str(path.resolve())],
            capture_output=True, timeout=15, check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(message) from exc
    try:
        if len(probe.stdout) > 65536:
            raise ValueError
        info = json.loads(probe.stdout)
        streams = info["streams"]
        fmt = info["format"]
        if not isinstance(streams, list) or not all(isinstance(s, dict) for s in streams) or not isinstance(fmt, dict):
            raise ValueError
        video = [s for s in streams if s["codec_type"] == "video"]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        length = float(fmt["duration"])
        if (not math.isfinite(length) or not 5 <= length <= 60 or
                not isinstance(fmt.get("format_name"), str) or "mp4" not in fmt["format_name"].split(",")
                or len(video) != 1 or len(audio) > 1 or len(streams) != len(video) + len(audio)):
            raise ValueError
        v = video[0]
        width, height = int(v["width"]), int(v["height"])
        # Use the actual 20–30fps H.264 MP4 profile that the card previews use.
        # Direct admits more codecs, but unsupported formats fail closed.
        if not 360 <= min(width, height) <= max(width, height) <= 4096:
            raise ValueError
        ratio = width / height
        ratios = (3, 2, 1.9, 1.91, 16/9, 4/3, 1, 3/4, 4/5, 9/16, 1/2, 1/3)
        if (v["codec_name"] != "h264" or not any(abs(ratio - x) <= 0.015 for x in ratios)
                or not 20 <= float(Fraction(v["avg_frame_rate"])) <= 30):
            raise ValueError
        if audio and (audio[0]["codec_name"] != "aac" or int(audio[0]["sample_rate"]) < 44000
                      or int(audio[0]["channels"]) != 2 or int(audio[0]["bit_rate"]) < 16000):
            raise ValueError
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError(message) from exc
    except ZeroDivisionError as exc:
        raise ValueError(message) from exc
    try:
        with path.open("rb") as stream:
            data = stream.read(DIRECT_VIDEO_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError("Файл видео недоступен.") from exc
    if not data or len(data) > DIRECT_VIDEO_MAX_BYTES:
        raise ValueError(message)
    return data


def read_metrotherapy_ad_video(
    *, job_id: str, staff_id: int, rendered_video: dict[str, Any] | None = None,
) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ValueError("Некорректный номер креатива.")
    require_current_image_price(rendered_video, media="видео")
    scope_id = f"staff:{staff_id}"
    try:
        if rendered_video is not None:
            if rendered_video.get("mime_type") != "video/mp4":
                raise ValueError("Для Директа нужен MP4.")
            with tempfile.TemporaryDirectory(prefix="metro-ad-video-") as directory:
                path = download_bound_asset(rendered_video, scope_id=scope_id, source_job_id=job_id,
                                            output_dir=directory, kind="video")
                return _validated_ad_video(path)
        job = poll_metrotherapy_visual(job_id=job_id, scope_id=scope_id)
        if job.kind != "video" or job.status != "succeeded" or not job.asset_ready:
            raise ValueError("Нужно готовое видео из вашей студии креативов.")
        path = materialize_metrotherapy_visual(job)
    except VisualCreativeGatewayError as exc:
        raise ValueError("Видео недоступно в вашей студии креативов.") from exc
    try:
        return _validated_ad_video(path)
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("Unable to remove temporary ad video")


__all__ = [
    "build_metrotherapy_visual_brief",
    "create_metrotherapy_visual",
    "materialize_metrotherapy_visual",
    "inspect_owner_supplied_ad_image",
    "poll_metrotherapy_visual",
    "read_metrotherapy_ad_image",
    "read_metrotherapy_ad_video",
    "visual_wait_seconds",
]
