from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import services.messenger.progress_charts as charts


class _Cursor:
    def fetchall(self):
        return [
            {
                "id": 42,
                "day": "2026-07-01",
                "slot": "morning",
                "kind": "work",
                "anchor_id": 1,
                "pre_score": 1,
                "post_score": 2,
                "audio_sent": 1,
            }
        ]


class _Conn:
    def execute(self, *_args, **_kwargs):
        return _Cursor()


@contextmanager
def _fake_db():
    yield _Conn()


def test_vk_progress_chart_reuses_existing_stable_cache(monkeypatch, tmp_path: Path):
    user_id = 987654321
    out_dir = tmp_path / "cache" / "metrotherapy_vk_charts"
    out_dir.mkdir(parents=True, exist_ok=True)
    record = _Cursor().fetchall()[0]
    cache_key = charts._chart_cache_fingerprint([record])
    cached_path = out_dir / f"progress_{user_id}_all_42_1_native1_{cache_key}.png"
    monkeypatch.setattr(charts, "DATA_DIR", tmp_path)
    monkeypatch.setattr(charts, "get_db_ro", _fake_db)
    assert charts.build_vk_mood_progress_chart_path(user_id) == cached_path.resolve()
    png = cached_path.read_bytes()

    old_mtime = 1_700_000_000
    os.utime(cached_path, (old_mtime, old_mtime))

    monkeypatch.setattr(charts, "DATA_DIR", tmp_path)
    monkeypatch.setattr(charts, "get_db_ro", _fake_db)

    result = charts.build_vk_mood_progress_chart_path(user_id)

    assert result == cached_path.resolve()
    assert cached_path.read_bytes() == png
    assert cached_path.stat().st_mtime == old_mtime


def test_cache_fingerprint_changes_after_post_score():
    before = _Cursor().fetchall()[0]
    after = {**before, "post_score": 8}
    assert charts._chart_cache_fingerprint([before]) != charts._chart_cache_fingerprint([after])


def test_progress_period_rejects_unknown_values():
    assert charts._progress_period("today") == "today"
    assert charts._progress_period("yesterday") == "yesterday"
    assert charts._progress_period("anything_else") == "all"

def test_corrupt_cached_png_is_replaced(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(charts, "DATA_DIR", tmp_path)
    monkeypatch.setattr(charts, "get_db_ro", _fake_db)
    path = charts.build_vk_mood_progress_chart_path(987654321)
    assert path is not None
    original = path.read_bytes()
    path.write_bytes(b"truncated")
    assert charts.build_vk_mood_progress_chart_path(987654321) == path
    assert path.read_bytes() == original


def test_same_chart_fingerprint_is_rendered_once_under_concurrent_demand(monkeypatch, tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(charts, "DATA_DIR", tmp_path)
    monkeypatch.setattr(charts, "get_db_ro", _fake_db)
    render = charts.render_chart
    barrier = threading.Barrier(2)
    calls = []

    def competing_render(chart):
        calls.append(chart)
        try:
            barrier.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return render(chart)

    monkeypatch.setattr(charts, "render_chart", competing_render)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(charts.build_vk_mood_progress_chart_path, [987654321] * 2))
    assert results[0] == results[1] and results[0] is not None
    assert len(calls) == 1


def test_unrelated_accounts_render_concurrently_without_global_cache_lock(monkeypatch, tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(charts, "DATA_DIR", tmp_path)
    monkeypatch.setattr(charts, "get_db_ro", _fake_db)
    render = charts.render_chart
    barrier = threading.Barrier(2)
    calls = []

    def competing_render(chart):
        calls.append(chart)
        barrier.wait(timeout=3)
        return render(chart)

    monkeypatch.setattr(charts, "render_chart", competing_render)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(charts.build_vk_mood_progress_chart_snapshot, [987654321, 987654322]))
    assert len(calls) == 2 and all(result is not None for result in results)
    assert results[0].data == results[1].data  # the fixture uses identical, independent history
    out_dir = tmp_path / "cache" / "metrotherapy_vk_charts"
    assert len(list(out_dir.glob("progress_*.png"))) == 2
