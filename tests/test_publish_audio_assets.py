from __future__ import annotations

import importlib.util
import multiprocessing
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


def test_out_of_range_track_is_rejected(tmp_path: Path):
    src = source(tmp_path)
    (src / "full" / "1001_Нельзя.mp3").write_bytes(b"X" * 2048)
    with pytest.raises(ValueError, match="invalid anchor"):
        publisher.stage(src, tmp_path / "state")


def test_interrupted_switch_before_current_is_recovered(tmp_path: Path, monkeypatch):
    src = source(tmp_path)
    state = tmp_path / "state"
    first = publisher.stage(src, state)
    publisher.activate(state, first.name)
    (src / "full" / "02_Вечер.mp3").write_bytes(b"E" * 2048)
    second = publisher.stage(src, state)
    real_swap = publisher.swap

    def interrupted(link, target):
        if link.name == "current":
            raise OSError("simulated power loss before current pointer switch")
        return real_swap(link, target)

    monkeypatch.setattr(publisher, "swap", interrupted)
    with pytest.raises(OSError, match="power loss"):
        publisher.activate(state, second.name)
    monkeypatch.setattr(publisher, "swap", real_swap)
    publisher.activate(state, second.name)
    assert (state / "current").resolve() == second
    assert (state / "previous").resolve() == first
    assert not (state / ".publication-journal.json").exists()


def test_interrupted_switch_after_current_is_recovered(tmp_path: Path, monkeypatch):
    src = source(tmp_path)
    state = tmp_path / "state"
    first = publisher.stage(src, state)
    publisher.activate(state, first.name)
    (src / "full" / "02_Вечер.mp3").write_bytes(b"E" * 2048)
    second = publisher.stage(src, state)
    real_swap = publisher.swap
    fired = False

    def interrupted(link, target):
        nonlocal fired
        real_swap(link, target)
        if link.name == "current" and not fired:
            fired = True
            raise OSError("simulated process kill after current switch")

    monkeypatch.setattr(publisher, "swap", interrupted)
    with pytest.raises(OSError, match="process kill"):
        publisher.activate(state, second.name)
    monkeypatch.setattr(publisher, "swap", real_swap)
    assert publisher.rollback(state) == first
    assert (state / "previous").resolve() == second
    assert not (state / ".publication-journal.json").exists()


def _activate_worker(state: str, sha: str, results) -> None:
    try:
        publisher.activate(Path(state), sha)
        results.put("ok")
    except (OSError, ValueError) as exc:
        results.put(f"{type(exc).__name__}: {exc}")


def test_parallel_activations_keep_coherent_rollback(tmp_path: Path):
    src = source(tmp_path)
    state = tmp_path / "state"
    first = publisher.stage(src, state)
    publisher.activate(state, first.name)
    (src / "full" / "02_Вечер.mp3").write_bytes(b"E" * 2048)
    second = publisher.stage(src, state)
    (src / "full" / "02_Вечер.mp3").write_bytes(b"F" * 2048)
    third = publisher.stage(src, state)

    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    procs = [
        ctx.Process(target=_activate_worker, args=(str(state), path.name, queue))
        for path in (second, third)
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=20)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        assert proc.exitcode == 0
    assert [queue.get(timeout=5) for _ in procs] == ["ok", "ok"]
    current = (state / "current").resolve(strict=True)
    previous = (state / "previous").resolve(strict=True)
    assert current in {second, third}
    assert previous in {first, second, third} - {current}
    assert publisher.rollback(state) == previous
    assert not (state / ".publication-journal.json").exists()
