"""One bounded local native PNG renderer for existing Metrotherapy chart owners."""
from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import subprocess  # nosec B404 - fixed executable, no shell, JSON not argv
import threading
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1] / "native" / "chart_renderer"
_MAX_REQUEST = 8 * 1024 * 1024
_MAX_PNG = 16 * 1024 * 1024
_MAX_AD_IMAGE = 6 * 1024 * 1024
_TIMEOUT_SECONDS = 8
_CONCURRENT_RENDERERS = threading.BoundedSemaphore(4)
_AD_IMAGE_INSPECTOR = threading.BoundedSemaphore(1)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ChartRenderError(RuntimeError):
    """A missing, busy, invalid or failed native renderer."""


class AdImageValidationError(ValueError):
    """A bounded native inspection failed; reason is a fixed machine code."""


@dataclass(frozen=True)
class Axis:
    label: str
    min: float
    max: float
    ticks: tuple[float, ...]


@dataclass(frozen=True)
class Tick:
    x: float
    label: str


@dataclass(frozen=True)
class Series:
    label: str
    color: tuple[int, int, int]
    kind: str
    values: tuple[tuple[float, float | None], ...]
    secondary: bool = False
    bar_width: float | None = None


@dataclass(frozen=True)
class Chart:
    width: int
    height: int
    title: str
    x_label: str
    x_min: float
    x_max: float
    x_ticks: tuple[Tick, ...]
    y: Axis
    secondary_y: Axis | None
    series: tuple[Series, ...]
    x_context: str = ""
    zero_line: bool = False


RED = (255, 0, 0)
BLUE = (0, 0, 255)
DEFAULT_BLUE = (31, 119, 180)
ORANGE = (255, 127, 14)


def finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def indexed_series(
    label: str, color: tuple[int, int, int], values: list[float | None], *,
    start: int = 0, kind: str = "line", secondary: bool = False, bar_width: float | None = None,
) -> Series:
    return Series(label, color, kind, tuple((float(i), value) for i, value in enumerate(values, start)), secondary, bar_width)


def x_bounds(count: int, *, start: int = 0, bars: bool = False) -> tuple[float, float]:
    last = start + max(0, count - 1)
    margin = max(0.5 if bars else 0.05, (last-start)*0.05)
    return start - margin, last + margin


def automatic_axis(label: str, values: list[float | None], *, include_zero: bool = False, integers: bool = False) -> Axis:
    valid = [value for value in values if value is not None and math.isfinite(value)]
    if not valid:
        valid = [0.0, 1.0]
    if include_zero:
        valid.append(0.0)
    lo, hi = min(valid), max(valid)
    if lo == hi:
        pad = max(1.0, abs(lo)*0.05)
        lo, hi = lo-pad, hi+pad
    spread = hi-lo
    if not math.isfinite(spread) or spread <= 0.0:
        raise ChartRenderError("chart_invalid_axis")
    raw_step = spread / 5
    scale = 10 ** math.floor(math.log10(raw_step))
    step = next((m * scale for m in (1, 2, 2.5, 5, 10) if m * scale >= raw_step), 10*scale)
    if integers:
        step = max(1.0, math.ceil(step))
    bottom, top = math.floor(lo/step)*step, math.ceil(hi/step)*step
    if include_zero and min(valid) >= 0:
        bottom = 0.0
    if top <= bottom:
        top = bottom + step
    n = min(32, int(round((top-bottom)/step))+1)
    ticks = tuple(min(top, max(bottom, bottom+i*step)) for i in range(n))
    if not all(math.isfinite(x) for x in (bottom, top, *ticks)):
        raise ChartRenderError("chart_invalid_axis")
    return Axis(label, bottom, top, ticks)


def _paths() -> tuple[Path, Path, Path]:
    binary = _ROOT / "bin" / ("metro-chart-renderer.exe" if os.name == "nt" else "metro-chart-renderer")
    return binary, _ROOT / "fonts" / "DejaVuSans.ttf", _ROOT / "fonts" / "DejaVuSans-Bold.ttf"


def chart_payload(chart: Chart) -> bytes:
    try:
        data = json.dumps(asdict(chart), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ChartRenderError("chart_invalid_request") from exc
    if len(data) > _MAX_REQUEST:
        raise ChartRenderError("chart_request_too_large")
    return data


def chart_cache_key(chart: Chart) -> str:
    # Full content, including points beyond the last 20, state ratings, axes,
    # date labels, title and renderer version. Never alias different histories.
    return "native-chart-v1:" + hashlib.sha256(chart_payload(chart)).hexdigest()


def validate_png(data: bytes, width: int, height: int) -> None:
    if (len(data) < 45 or len(data) > _MAX_PNG or not data.startswith(_PNG_SIGNATURE)
            or data[8:16] != b"\x00\x00\x00\rIHDR"
            or struct.unpack(">II", data[16:24]) != (width, height)
            or data[-12:] != b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        raise ChartRenderError("chart_invalid_png")
    offset, has_image_data = 8, False
    while offset < len(data):
        if len(data) - offset < 12:
            raise ChartRenderError("chart_invalid_png")
        size = struct.unpack_from(">I", data, offset)[0]
        end = offset + size + 12
        if end > len(data):
            raise ChartRenderError("chart_invalid_png")
        chunk_type = data[offset+4:offset+8]
        expected = struct.unpack_from(">I", data, end-4)[0]
        if zlib.crc32(memoryview(data)[offset+4:end-4]) & 0xFFFFFFFF != expected:
            raise ChartRenderError("chart_invalid_png")
        if chunk_type == b"IDAT":
            has_image_data = True
        if chunk_type == b"IEND" and (end != len(data) or size != 0):
            raise ChartRenderError("chart_invalid_png")
        offset = end
    if not has_image_data:
        raise ChartRenderError("chart_invalid_png")


def _execute_renderer(arguments: list[str], data: bytes) -> bytes:
    if not _CONCURRENT_RENDERERS.acquire(timeout=_TIMEOUT_SECONDS):
        raise ChartRenderError("chart_renderer_busy")
    try:
        try:
            completed = subprocess.run(  # nosec B603 - fixed executable, trusted flags only
                arguments, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=_TIMEOUT_SECONDS, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ChartRenderError("chart_renderer_failed") from exc
        if completed.returncode != 0:
            # Do not log request content, child stderr, or customer data.
            raise ChartRenderError("chart_renderer_failed")
        return completed.stdout
    finally:
        _CONCURRENT_RENDERERS.release()


def render_chart(chart: Chart) -> bytes:
    data = chart_payload(chart)
    binary, font, bold = _paths()
    if not all(path.is_file() for path in (binary, font, bold)):
        raise ChartRenderError("chart_renderer_unavailable")
    output = _execute_renderer([str(binary), str(font), str(bold)], data)
    validate_png(output, chart.width, chart.height)
    return output


def validate_ad_image(data: bytes) -> None:
    """Verify the original still-image bytes without decoding in Python."""
    if len(data) > _MAX_AD_IMAGE:
        raise AdImageValidationError("too_large")
    binary, _, _ = _paths()
    if not binary.is_file() or not _AD_IMAGE_INSPECTOR.acquire(timeout=_TIMEOUT_SECONDS):
        raise AdImageValidationError("validator_unavailable")
    try:
        try:
            output = _execute_renderer([str(binary), "--validate-ad-image"], data)
        except ChartRenderError as exc:
            raise AdImageValidationError("validator_unavailable") from exc
        if output != b"AD_IMAGE_OK":
            raise AdImageValidationError({
                b"AD_IMAGE_TOO_LARGE": "too_large",
                b"AD_IMAGE_DIMENSIONS": "dimensions",
                b"AD_IMAGE_INVALID": "invalid",
            }.get(output, "validator_unavailable"))
    finally:
        _AD_IMAGE_INSPECTOR.release()


def check_renderer() -> None:
    """Hermetic readiness probe; no customer records, files or network."""
    chart = Chart(
        640, 480, "График", "", -0.5, 0.5, (Tick(0, "0"),),
        Axis("Оценка", -1, 1, (-1, 0, 1)), None,
        (indexed_series("Оценка", BLUE, [0.0]),),
    )
    validate_ad_image(render_chart(chart))
