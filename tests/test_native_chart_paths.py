from __future__ import annotations

import json
import struct
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from services import charts, chart_renderer
from services.chart_renderer import Axis, Chart, ChartRenderError, Tick, BLUE, indexed_series


def _check_png(png: bytes, width: int, height: int) -> None:
    chart_renderer.validate_png(png, width, height)
    # Only stdlib: validate every chunk CRC and decompress the actual RGB PNG.
    offset = 8
    compressed = bytearray()
    while offset < len(png):
        size = struct.unpack(">I", png[offset:offset+4])[0]
        kind = png[offset+4:offset+8]
        payload = png[offset+8:offset+8+size]
        crc = struct.unpack(">I", png[offset+8+size:offset+12+size])[0]
        assert zlib.crc32(kind + payload) & 0xFFFFFFFF == crc
        if kind == b"IDAT":
            compressed.extend(payload)
        offset += size + 12
    raw = zlib.decompress(compressed)
    assert len(raw) == height*(1+width*3)
    assert any(value != 255 for value in raw)


def _rows():
    start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    return [
        {"created": (start+timedelta(days=i)).isoformat(),
         "day": (start+timedelta(days=i)).date().isoformat(),
         "pre": None if i == 3 else float(i%11)-5, "post": float(i%11)-1,
         "rating": float(i%10)+1}
        for i in range(24)
    ]


def test_native_user_chart_entrypoints_render_real_pngs_without_matplotlib(monkeypatch):
    import builtins
    original_import = builtins.__import__
    def fail_matplotlib(name, *args, **kwargs):
        if name.startswith(("matplotlib", "PIL")):
            raise AssertionError("legacy renderer imported")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", fail_matplotlib)
    rows = _rows()
    charts._CHART_CACHE.clear()
    _check_png(charts.plot_mood("Работа: динамика", rows), 1280, 672)
    _check_png(charts.plot_overall(rows[:12], rows[12:]), 1280, 672)
    _check_png(charts.plot_state_ratings("Состояние", rows), 1280, 672)
    _check_png(charts.plot_tariffs_dynamics(
        "Цена/оплаты", [{"created": rows[0]["created"], "new_price": 100}], [{"day": rows[0]["day"], "cnt": 4}]
    ), 1312, 704)
    _check_png(charts.plot_mood("Пустой график", []), 1280, 672)
    _check_png(charts.plot_mood("Одна практика", rows[:1]), 1280, 672)


def test_native_chart_cache_distinguishes_full_history_ratings_and_titles(monkeypatch):
    rendered = []
    def inspect(spec: Chart) -> bytes:
        rendered.append(spec)
        return str(len(rendered)).encode()
    monkeypatch.setattr(charts, "render_chart", inspect)
    charts._CHART_CACHE.clear()
    original = _rows()
    updated = [dict(row) for row in original]
    updated[0]["pre"] = 9  # older than last 20
    first = charts.plot_mood("Работа", original)
    assert charts.plot_mood("Работа", original) == first
    assert charts.plot_mood("Работа", updated) != first
    assert rendered[-1].series[1].values[0][1] == 9
    assert rendered[-1].series[1].values[3][1] is None
    state_before = charts.plot_state_ratings("Состояние", original)
    updated[0]["rating"] = 9
    assert charts.plot_state_ratings("Состояние", updated) != state_before
    assert charts.plot_state_ratings("Иное название", updated) != state_before
    payload = json.loads(chart_renderer.chart_payload(rendered[-1]))
    assert payload["y"]["min"] == 0.5
    assert payload["y"]["max"] == 10.5
    charts._CHART_CACHE.clear()


def test_native_renderer_fails_closed_when_missing_or_invalid(monkeypatch, tmp_path: Path):
    chart = Chart(640, 360, "График", "", -0.5, 0.5, (Tick(0, ""),),
                  Axis("Оценка", -1, 1, (-1, 0, 1)), None, (indexed_series("Оценка", BLUE, [0.0]),))
    files = tuple(tmp_path / name for name in ("renderer", "font", "bold"))
    monkeypatch.setattr(chart_renderer, "_paths", lambda: files)
    with pytest.raises(ChartRenderError, match="unavailable"):
        chart_renderer.render_chart(chart)
    for path in files:
        path.touch()
    with patch.object(chart_renderer.subprocess, "run") as call:
        call.return_value.returncode = 0
        call.return_value.stdout = b"invalid"
        with pytest.raises(ChartRenderError, match="invalid_png"):
            chart_renderer.render_chart(chart)
        call.return_value.returncode = 1
        with pytest.raises(ChartRenderError, match="failed"):
            chart_renderer.render_chart(chart)
        assert call.call_args.kwargs["timeout"] == 8
        assert call.call_args.kwargs["check"] is False


def test_operator_histogram_and_retention_previews_preserve_points(monkeypatch, tmp_path):
    import builtins
    from dashboard import sla_dashboard, sla_retention_money, native_plots
    original_import = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name.startswith(("matplotlib", "PIL")):
            raise AssertionError("legacy renderer imported")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)
    histogram = sla_dashboard._histogram_chart("start_to_mood", [1., 1., 2., 4.], 3.)
    assert histogram is not None
    assert sum(count for _, count in histogram.series[0].values) == 4
    assert histogram.series[1].values[0][0] == 3.
    _check_png(chart_renderer.render_chart(histogram), 1280, 720)
    _check_png(chart_renderer.render_chart(sla_dashboard._histogram_chart("equal", [100., 100.], 1000.)), 1280, 720)
    assert sla_dashboard._histogram_chart("empty", [], 1000.) is None
    figures = sla_retention_money.build_figures(mau=10000)
    assert len(figures) == 3
    assert figures[2].series[0].values == tuple(
        (row["sla_latency_ms"], row["monthly_revenue_rub"])
        for row in sla_retention_money.model_rows(mau=10000)
    )
    opened = []
    output = tmp_path / "plots"
    output.mkdir()
    monkeypatch.setattr(native_plots.tempfile, "mkdtemp", lambda **kwargs: str(output))
    monkeypatch.setattr(native_plots.webbrowser, "open", opened.append)
    files = native_plots.show_charts(figures)
    assert len(files) == len(opened) == 3
    for path in files:
        assert path.as_uri() in opened
        _check_png(path.read_bytes(), 1280, 720)


def test_native_png_validation_detects_corrupt_payload():
    chart = Chart(640, 360, "График", "", -0.5, 0.5, (Tick(0, ""),),
                  Axis("Оценка", -1, 1, (-1, 0, 1)), None, (indexed_series("Оценка", BLUE, [0.0]),))
    png = bytearray(chart_renderer.render_chart(chart))
    offset = png.index(b"IDAT") + 4
    png[offset] ^= 0x40
    with pytest.raises(ChartRenderError, match="invalid_png"):
        chart_renderer.validate_png(bytes(png), 640, 360)


def test_tariff_chart_aligns_actual_days_not_unrelated_sequence_indexes(monkeypatch):
    collected = []
    monkeypatch.setattr(charts, "render_chart", lambda chart: collected.append(chart) or b"test")
    charts._CHART_CACHE.clear()
    charts.plot_tariffs_dynamics("Цены и оплаты",
        [{"created": "2026-12-01T10:00:00Z", "new_price": 100},
         {"created": "2026-12-08T10:00:00Z", "new_price": 150}],
        [{"day": "2026-12-04", "cnt": 3}])
    spec = collected[-1]
    assert spec.x_label == "Дата"
    assert spec.series[0].values == ((0.0, 100.0), (7.0, 150.0))
    assert spec.series[1].values == ((3.0, 3.0),)
    assert [t.label for t in spec.x_ticks] == ["01.12.26", "04.12.26", "08.12.26"]
    charts.plot_tariffs_dynamics("Некорректная дата", [{"created": "invalid", "new_price": 100}], [])
    assert collected[-1].x_label == "Порядок записей (не календарь)"
    charts._CHART_CACHE.clear()


def test_native_studio_inspection_accepts_real_jpeg_png_and_rejects_bad_bytes(monkeypatch, tmp_path):
    fixtures = Path(__file__).parent / "fixtures" / "native_chart"
    for path in fixtures.iterdir():
        if path.suffix not in {".jpg", ".png"}:
            continue
        data = path.read_bytes()
        chart_renderer.validate_ad_image(data)
        with pytest.raises(chart_renderer.AdImageValidationError, match="invalid"):
            chart_renderer.validate_ad_image(data[:-12])
    with pytest.raises(chart_renderer.AdImageValidationError, match="too_large"):
        chart_renderer.validate_ad_image(b"0" * (6 * 1024 * 1024 + 1))
    with pytest.raises(chart_renderer.AdImageValidationError, match="invalid"):
        chart_renderer.validate_ad_image(b"not an image")
    tiny = Chart(640, 360, "График", "", -0.5, 0.5, (Tick(0, ""),),
                 Axis("Оценка", -1, 1, (-1, 0, 1)), None, (indexed_series("Оценка", BLUE, [0.0]),))
    with pytest.raises(chart_renderer.AdImageValidationError, match="dimensions"):
        chart_renderer.validate_ad_image(chart_renderer.render_chart(tiny))
    data = (fixtures / "ad-baseline.jpg").read_bytes()
    missing = (tmp_path / "renderer", tmp_path / "font", tmp_path / "bold")
    monkeypatch.setattr(chart_renderer, "_paths", lambda: missing)
    with pytest.raises(chart_renderer.AdImageValidationError, match="validator_unavailable"):
        chart_renderer.validate_ad_image(data)
    missing[0].touch()
    with patch.object(chart_renderer.subprocess, "run") as call:
        call.return_value.returncode = 0
        call.return_value.stdout = b"unexpected"
        with pytest.raises(chart_renderer.AdImageValidationError, match="validator_unavailable"):
            chart_renderer.validate_ad_image(data)
        call.return_value.returncode = 1
        with pytest.raises(chart_renderer.AdImageValidationError, match="validator_unavailable"):
            chart_renderer.validate_ad_image(data)
