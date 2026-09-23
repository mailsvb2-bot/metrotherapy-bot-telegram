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


def test_restore_drill_script_self_cleans_on_success_and_failure(monkeypatch) -> None:
    from scripts import postgres_restore_drill as drill

    cleaned: list[str] = []
    monkeypatch.setattr(drill, "_target_url", lambda: "postgresql://example/drill")
    monkeypatch.setattr(drill, "_reset_target_database", lambda target: cleaned.append(target))
    monkeypatch.setattr(drill, "restore_drill", lambda *, dump_path: None)

    drill.restore_drill_with_cleanup(dump_path=Path("/tmp/unused.dump"))
    assert cleaned == ["postgresql://example/drill"]

    cleaned.clear()

    def fail(*, dump_path: Path) -> None:
        raise SystemExit("restore failed")

    monkeypatch.setattr(drill, "restore_drill", fail)
    try:
        drill.restore_drill_with_cleanup(dump_path=Path("/tmp/unused.dump"))
    except SystemExit as exc:
        assert str(exc) == "restore failed"
    else:
        raise AssertionError("restore failure must propagate")
    assert cleaned == ["postgresql://example/drill"]
