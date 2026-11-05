from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "scripts" / "publish_audio_assets.py"
spec = importlib.util.spec_from_file_location("publish_audio_assets", MODULE)
assert spec and spec.loader
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    (root / "demo").mkdir(parents=True)
    (root / "full").mkdir()
    (root / "demo" / "home.opus").write_bytes(b"A" * 2048)
    (root / "demo" / "work.opus").write_bytes(b"B" * 2048)
    (root / "full" / "01_Утро.mp3").write_bytes(b"C" * 2048)
    (root / "full" / "02_Вечер.mp3").write_bytes(b"D" * 2048)
    return root


def test_stage_activate_rollback_preserves_original_names(tmp_path: Path):
    src = source(tmp_path)
    state = tmp_path / "state"
    first = publisher.stage(src, state)
    assert publisher.stage(src, state) == first
    publisher.activate(state, first.name)
    assert (state / "current" / "full" / "01_Утро.mp3").exists()
    (src / "full" / "02_Вечер.mp3").write_bytes(b"E" * 2048)
    second = publisher.stage(src, state)
    assert second != first
    publisher.activate(state, second.name)
    assert (state / "previous").resolve() == first
    assert publisher.rollback(state) == first
    assert (state / "previous").resolve() == second


def test_duplicate_track_number_is_rejected(tmp_path: Path):
    src = source(tmp_path)
    (src / "full" / "1_duplicate.opus").write_bytes(b"X" * 2048)
    with pytest.raises(ValueError, match="duplicate"):
        publisher.stage(src, tmp_path / "state")


def test_unknown_release_is_rejected(tmp_path: Path):
    with pytest.raises((ValueError, FileNotFoundError)):
        publisher.activate(tmp_path / "state", "0" * 64)


def test_symlinked_track_is_rejected(tmp_path: Path):
    src = source(tmp_path)
    (src / "full" / "03_test.mp3").symlink_to(src / "full" / "01_Утро.mp3")
    with pytest.raises(ValueError, match="unsupported"):
        publisher.stage(src, tmp_path / "state")


def test_missing_evening_track_is_rejected(tmp_path: Path):
    src = source(tmp_path)
    (src / "full" / "02_Вечер.mp3").unlink()
    with pytest.raises(ValueError, match="odd and even"):
        publisher.stage(src, tmp_path / "state")
