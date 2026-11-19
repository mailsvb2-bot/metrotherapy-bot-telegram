from __future__ import annotations

from pathlib import Path

from scripts import smoke


def test_smoke_never_deletes_sealed_release_bytecode(monkeypatch, tmp_path: Path):
    marker = tmp_path / ".release.json"
    marker.write_text('{"sha":"synthetic"}', encoding="utf-8")
    cache_dir = tmp_path / "handlers" / "__pycache__"
    cache_dir.mkdir(parents=True)
    compiled = cache_dir / "example.cpython-312.pyc"
    compiled.write_bytes(b"sealed-bytecode")
    monkeypatch.setattr(smoke, "ROOT", tmp_path)

    assert smoke._is_sealed_release()
    smoke._cleanup_release_artifacts()

    assert compiled.read_bytes() == b"sealed-bytecode"


def test_smoke_cleans_unsealed_dev_artifacts(monkeypatch, tmp_path: Path):
    cache_dir = tmp_path / "handlers" / "__pycache__"
    cache_dir.mkdir(parents=True)
    (cache_dir / "example.cpython-312.pyc").write_bytes(b"temporary")
    monkeypatch.setattr(smoke, "ROOT", tmp_path)

    assert not smoke._is_sealed_release()
    smoke._cleanup_release_artifacts()

    assert not cache_dir.exists()
