from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.messenger import audio_delivery, audio_progress
from services.messenger.audio_progress import AudioProgressItem


def item(path: Path) -> AudioProgressItem:
    return AudioProgressItem(ordinal=1, anchor=1, title="Morning", path=path)


def test_pending_audio_keeps_issued_version_after_catalog_switch(tmp_path: Path, monkeypatch):
    original = tmp_path / "version-a" / "full" / "01_Утро.mp3"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"first bytes")
    current = tmp_path / "version-b" / "full" / "01_Утро.mp3"
    current.parent.mkdir(parents=True)
    current.write_bytes(b"new bytes")
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {
            "pending_anchor": 1,
            "pending_title": "First version",
            "pending_path": str(original),
        },
    )
    monkeypatch.setattr(audio_progress, "get_audio_item_by_anchor", lambda anchor: item(current))
    resolved = audio_progress.get_pending_audio_item(42)
    assert resolved is not None
    assert resolved.path == original
    assert resolved.title == "First version"


def test_confirmation_resolves_exact_pending_version(tmp_path: Path, monkeypatch):
    original = tmp_path / "01_Утро.mp3"
    original.write_bytes(b"original")
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {
            "pending_anchor": 1, "pending_title": "Original",
            "pending_path": str(original), "pending_platform": "telegram",
        },
    )
    captured = []
    monkeypatch.setattr(
        audio_progress._legacy, "record_audio_delivery",
        lambda *a, **kw: captured.append(kw["item"]),
    )
    monkeypatch.setattr(audio_progress._legacy, "log_audio_timeline_event", lambda *a, **kw: None)
    confirmed = audio_progress.confirm_pending_audio_delivery(42)
    assert confirmed is not None and confirmed.path == original
    assert captured[0].path == original


def test_missing_version_fails_closed(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {"pending_anchor": 1, "pending_path": None},
    )
    with pytest.raises(ValueError, match="no pinned media path"):
        audio_progress.get_pending_audio_item(42)


def test_pin_media_resolves_current_symlink(tmp_path: Path):
    root = tmp_path / "releases"
    first = root / "version-a"
    first.mkdir(parents=True)
    path = first / "01_Утро.mp3"
    path.write_bytes(b"one")
    current = tmp_path / "current"
    current.symlink_to(first, target_is_directory=True)
    pinned = audio_delivery._pin_media(item(current / "01_Утро.mp3"))
    assert pinned.path == path
    second = root / "version-b"
    second.mkdir()
    (second / "01_Утро.mp3").write_bytes(b"two")
    current.unlink()
    current.symlink_to(second, target_is_directory=True)
    assert pinned.path.read_bytes() == b"one"


def test_cache_key_changes_with_bytes_even_when_filename_same(tmp_path: Path, monkeypatch):
    path = tmp_path / "01_Утро.mp3"
    keys = []

    async def stub(*args, **kwargs):
        keys.append(kwargs["key"])
        return object()

    import services.fast_send_audio as fast_send
    monkeypatch.setattr(fast_send, "send_audio_cached", stub)
    path.write_bytes(b"one")
    asyncio.run(audio_delivery._send_telegram_audio(None, "123", item(path)))
    path.write_bytes(b"two")
    asyncio.run(audio_delivery._send_telegram_audio(None, "123", item(path)))
    assert keys[0] != keys[1]
    assert hashlib.sha256(b"one").hexdigest() in keys[0]
    assert hashlib.sha256(b"two").hexdigest() in keys[1]


def test_replay_prefers_pending_over_current_catalog(tmp_path: Path, monkeypatch):
    old = item(tmp_path / "old.mp3")
    snapshot = SimpleNamespace(user_id=12, pending_item=old, last_anchor=1)
    monkeypatch.setattr(audio_delivery, "get_audio_item_by_anchor",
                        lambda a: item(tmp_path / "new.mp3"))
    assert audio_delivery._explicit_replay_item(snapshot, anchor=1) is old
