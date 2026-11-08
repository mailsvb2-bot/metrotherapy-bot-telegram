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


def test_last_confirmed_media_identity_uses_recorded_path(tmp_path: Path, monkeypatch):
    original = tmp_path / "old" / "01_Утро.mp3"
    original.parent.mkdir()
    original.write_bytes(b"old recording")
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {
            "last_anchor": 1, "last_title": "Original",
            "last_path": str(original),
        },
    )
    last = audio_progress.get_last_recorded_audio_item(42, anchor=1)
    assert last is not None
    assert last.path == original
    assert last.title == "Original"
    assert audio_progress.get_last_recorded_audio_item(42, anchor=2) is None


def test_last_confirmed_without_path_cannot_replay(monkeypatch):
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {"last_anchor": 1, "last_path": ""},
    )
    assert audio_progress.get_last_recorded_audio_item(42, anchor=1) is None


def test_pending_record_without_anchor_has_no_pending_media(monkeypatch):
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {"pending_anchor": None},
    )
    assert audio_progress.get_pending_audio_item(42) is None


def test_pending_record_rejects_bad_anchor(monkeypatch):
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {"pending_anchor": "invalid"},
    )
    assert audio_progress.get_pending_audio_item(42) is None


def test_replay_rejects_mismatched_or_malformed_anchors(tmp_path: Path, monkeypatch):
    current = item(tmp_path / "current.mp3")
    snapshot = SimpleNamespace(user_id=42, pending_item=None, last_anchor=1)
    monkeypatch.setattr(audio_delivery, "get_last_recorded_audio_item", lambda *a, **kw: current)
    assert audio_delivery._explicit_replay_item(snapshot, anchor=1) is current
    assert audio_delivery._explicit_replay_item(snapshot, anchor=2) is None
    assert audio_delivery._explicit_replay_item(snapshot, anchor="not-a-number") is None
    assert audio_delivery._explicit_replay_item(
        SimpleNamespace(user_id=42, pending_item=None, last_anchor=None)
    ) is None


def test_pin_media_does_not_fake_nonexistent_file(tmp_path: Path):
    missing = item(tmp_path / "missing.mp3")
    assert audio_delivery._pin_media(missing) is missing


def test_next_audio_selects_first_and_skips_earlier_anchors(tmp_path: Path, monkeypatch):
    tracks = [
        AudioProgressItem(ordinal=i, anchor=i, title=f"Track {i}", path=tmp_path / f"{i}.mp3")
        for i in (1, 2, 3)
    ]
    monkeypatch.setattr(audio_progress, "list_full_series", lambda: tracks)
    monkeypatch.setattr(audio_progress._legacy, "get_last_progress", lambda *a, **kw: {"last_anchor": None})
    assert audio_progress.get_next_audio_item(42) is tracks[0]
    monkeypatch.setattr(audio_progress._legacy, "get_last_progress", lambda *a, **kw: {"last_anchor": "1"})
    assert audio_progress.get_next_audio_item(42) is tracks[1]
    monkeypatch.setattr(audio_progress._legacy, "get_last_progress", lambda *a, **kw: {"last_anchor": "2"})
    assert audio_progress.get_next_audio_item(42) is tracks[2]


def test_next_audio_handles_empty_invalid_and_completed_queues(tmp_path: Path, monkeypatch):
    first = item(tmp_path / "01.mp3")
    assert audio_progress.get_next_audio_item(42, sequence_key="demo") is None
    monkeypatch.setattr(audio_progress, "list_full_series", lambda: [])
    assert audio_progress.get_next_audio_item(42) is None

    monkeypatch.setattr(audio_progress, "list_full_series", lambda: [first])
    monkeypatch.setattr(audio_progress._legacy, "get_last_progress", lambda *a, **kw: {"last_anchor": "not-an-anchor"})
    assert audio_progress.get_next_audio_item(42) is first

    monkeypatch.setattr(audio_progress._legacy, "get_last_progress", lambda *a, **kw: {"last_anchor": 1})
    monkeypatch.setattr(audio_progress, "_can_loop_audio", lambda uid: False)
    assert audio_progress.get_next_audio_item(42) is None
    monkeypatch.setattr(audio_progress, "_can_loop_audio", lambda uid: True)
    assert audio_progress.get_next_audio_item(42) is first


def test_audio_progress_snapshot_preserves_pending_without_advancing(tmp_path: Path, monkeypatch):
    pinned = tmp_path / "old" / "01.mp3"
    pinned.parent.mkdir()
    pinned.write_bytes(b"original media")
    monkeypatch.setattr(
        audio_progress._legacy, "get_last_progress",
        lambda *a, **kw: {
            "last_anchor": None, "last_title": None,
            "last_platform": None, "last_confirmed_at": None,
            "pending_anchor": 1, "pending_title": "Original",
            "pending_path": str(pinned), "pending_platform": "telegram",
            "pending_delivered_at": "2026-11-05T00:00:00Z",
        },
    )
    newest = item(tmp_path / "new.mp3")
    monkeypatch.setattr(audio_progress, "list_full_series", lambda: [newest])
    snap = audio_progress.get_progress_snapshot(42)
    assert snap.pending_item is not None
    assert snap.pending_item.path == pinned
    assert snap.next_item == snap.pending_item
    assert snap.pending_platform == "telegram"
    assert snap.last_anchor is None
    demo = audio_progress.get_progress_snapshot(42, sequence_key="demo")
    assert demo.pending_item is not None
    assert demo.next_item == demo.pending_item


def test_confirm_returns_none_for_already_confirmed_audio(monkeypatch):
    monkeypatch.setattr(audio_progress._legacy, "get_last_progress",
                        lambda *a, **kw: {"pending_anchor": None})
    assert audio_progress.confirm_pending_audio_delivery(42) is None


def test_replay_prefers_confirmed_media_and_rejects_unknown_version(tmp_path: Path, monkeypatch):
    old = item(tmp_path / "confirmed.mp3")
    snapshot = SimpleNamespace(user_id=42, pending_item=None, last_anchor=1)
    monkeypatch.setattr(audio_delivery, "get_last_recorded_audio_item", lambda *a, **kw: old)
    assert audio_delivery._explicit_replay_item(snapshot) is old
    assert audio_delivery._explicit_replay_item(snapshot, anchor=1) is old
    monkeypatch.setattr(audio_delivery, "get_last_recorded_audio_item", lambda *a, **kw: None)
    assert audio_delivery._explicit_replay_item(snapshot, anchor=1) is None


def test_account_progress_overlay_pins_canonical_pending_media(monkeypatch):
    """A linked channel must replay canonical original bytes, not a reused anchor."""
    from contextlib import contextmanager
    from services.messenger import audio_progress_legacy as legacy

    class Cursor:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class FakeConnection:
        def execute(self, sql, args):
            if "SELECT pending_path, pending_title" in sql:
                assert args == (77, "full_series", 2)
                return Cursor({"pending_path": "/releases/old/full/02_original.mp3",
                               "pending_title": "Original evening"})
            raise AssertionError(f"unexpected query: {sql}")

    @contextmanager
    def fake_db():
        yield FakeConnection()

    monkeypatch.setattr(legacy, "db", fake_db)
    monkeypatch.setattr(legacy, "_canonical_account_id", lambda uid: 77)
    monkeypatch.setattr(legacy, "_account_delivery_platform", lambda *a: "vk")
    monkeypatch.setattr(
        legacy, "get_account_audio_state",
        lambda *a, **kw: SimpleNamespace(
            last_completed_audio_no=0, pending_audio_no=2, updated_at="now",
        ),
    )
    result = legacy._overlay_account_progress(
        123, sequence_key="full_series",
        progress={"last_anchor": 0, "pending_anchor": "bad", "pending_path": None},
    )
    assert result["pending_anchor"] == 2
    assert result["pending_title"] == "Original evening"
    assert result["pending_path"] == "/releases/old/full/02_original.mp3"
    assert result["pending_platform"] == "vk"
    assert result["pending_token"] is None
    assert result["pending_delivered_at"] == "now"


def test_account_progress_overlay_keeps_historic_confirmed_media(monkeypatch):
    """Account completion must never be resolved from the current catalog."""
    from contextlib import contextmanager
    from services.messenger import audio_progress_legacy as legacy

    class Cursor:
        def fetchone(self):
            return {"last_path": "/releases/old/full/01_original.mp3",
                    "last_title": "Original morning"}

    class FakeConnection:
        def execute(self, sql, args):
            assert "SELECT last_path, last_title" in sql
            assert args == (77, "full_series", 1)
            return Cursor()

    @contextmanager
    def fake_db():
        yield FakeConnection()

    monkeypatch.setattr(legacy, "db", fake_db)
    monkeypatch.setattr(legacy, "_canonical_account_id", lambda uid: 77)
    monkeypatch.setattr(legacy, "_account_completion_platform", lambda *a: "telegram")
    monkeypatch.setattr(
        legacy, "get_account_audio_state",
        lambda *a, **kw: SimpleNamespace(
            last_completed_audio_no=1, pending_audio_no=None, updated_at="confirmed",
        ),
    )
    result = legacy._overlay_account_progress(
        123, sequence_key="full_series", progress={"last_anchor": "broken"},
    )
    assert result["last_anchor"] == 1
    assert result["last_path"] == "/releases/old/full/01_original.mp3"
    assert result["last_title"] == "Original morning"
    assert result["last_platform"] == "telegram"
    assert result["last_confirmed_at"] == "confirmed"


def test_account_progress_overlay_never_replaces_existing_pending_version(monkeypatch):
    from services.messenger import audio_progress_legacy as legacy
    monkeypatch.setattr(legacy, "_canonical_account_id", lambda uid: uid)
    monkeypatch.setattr(
        legacy, "get_account_audio_state",
        lambda *a, **kw: SimpleNamespace(
            last_completed_audio_no=1, pending_audio_no=2, updated_at="now",
        ),
    )
    current = {"last_anchor": 1, "pending_anchor": 2,
               "pending_path": "/releases/older/full/02.mp3"}
    result = legacy._overlay_account_progress(
        123, sequence_key="full_series", progress=current,
    )
    assert result["pending_path"] == current["pending_path"]
    assert result["pending_anchor"] == 2
