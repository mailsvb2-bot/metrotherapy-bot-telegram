"""Explicit, local operator previews using the same native chart owner."""
from __future__ import annotations

import sys
import tempfile
import webbrowser
from pathlib import Path

from services.chart_renderer import Chart, render_chart


def show_charts(charts: list[Chart]) -> list[Path]:
    """Render a complete set before presenting any file; retain local PNGs for inspection."""
    images = [render_chart(chart) for chart in charts]
    if not images:
        return []
    folder = Path(tempfile.mkdtemp(prefix="metrotherapy-sla-"))
    paths = []
    for index, image in enumerate(images, start=1):
        path = folder / f"chart-{index}.png"
        path.write_bytes(image)
        paths.append(path)
    for path in paths:
        print(f"SLA_PLOT {path}", file=sys.stderr)
        try:
            # Browser receives only a local file URL; never send analytics off host.
            webbrowser.open(path.as_uri())
        except webbrowser.Error:
            pass  # The printed file is also usable on a headless server.
    return paths
