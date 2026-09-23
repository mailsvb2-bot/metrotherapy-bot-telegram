from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_daily_postgres_timer_always_cleans_restore_target() -> None:
    source = (ROOT / "scripts" / "install_postgres_backup_timer.py").read_text(encoding="utf-8")
    restore = "ExecStart={PYTHON} scripts/postgres_restore_drill.py --latest"
    cleanup = "ExecStopPost={PYTHON} scripts/postgres_restore_drill_cleanup.py"
    assert restore in source
    assert cleanup in source
    assert source.index(restore) < source.index(cleanup)
