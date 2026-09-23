from __future__ import annotations

import pytest

from scripts import postgres_restore_drill_cleanup as cleanup


def test_restore_drill_cleanup_uses_guarded_target(monkeypatch: pytest.MonkeyPatch) -> None:
    target = "postgresql://metro:secret@127.0.0.1:5432/metrotherapy_restore_drill"
    calls: list[str] = []

    monkeypatch.setattr(cleanup, "_target_url", lambda: target)
    monkeypatch.setattr(cleanup, "_reset_target_database", lambda value: calls.append(value))

    cleanup.cleanup_restore_drill()

    assert calls == [target]
