from __future__ import annotations

from pathlib import Path

import pytest

from scripts import post_deploy_verify as verify
from scripts import postgres_prepare_restore_drill_db as prepare


ROOT = Path(__file__).resolve().parents[1]


def test_db_exists_uses_validated_literal_instead_of_psql_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> str:
        calls.append(cmd)
        return "1"

    monkeypatch.setattr(prepare, "_run", fake_run)
    monkeypatch.setattr(prepare, "_runuser_binary", lambda: "/usr/sbin/runuser")

    assert prepare._db_exists("metrotherapy_restore_drill") is True
    assert len(calls) == 1
    cmd = calls[0]
    assert "--set" not in cmd
    sql = cmd[cmd.index("--command") + 1]
    assert sql == "SELECT 1 FROM pg_database WHERE datname = 'metrotherapy_restore_drill'"
    assert ":'target_db'" not in sql


def test_db_exists_rejects_unsafe_name_before_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        prepare,
        "_run",
        lambda _cmd: (_ for _ in ()).throw(AssertionError("must not execute")),
    )

    with pytest.raises(SystemExit):
        prepare._db_exists("restore_drill';DROP_DATABASE")


def test_restore_preparer_only_matches_same_database_server() -> None:
    production = "postgresql://metro:secret@127.0.0.1:5432/metrotherapy"
    local_drill = "postgresql://metro:secret@127.0.0.1:5432/metrotherapy_restore_drill"
    remote_drill = "postgresql://metro:secret@db.example.test:5432/metrotherapy_restore_drill"

    assert verify._same_database_server(local_drill, production) is True
    assert verify._same_database_server(remote_drill, production) is False
    assert verify._database_name_from_url(local_drill) == "metrotherapy_restore_drill"


def test_post_deploy_restore_drill_prepares_database_first() -> None:
    source = (ROOT / "scripts" / "post_deploy_verify.py").read_text(encoding="utf-8")
    prepare_index = source.index('"scripts/postgres_prepare_restore_drill_db.py"')
    restore_index = source.index('"scripts/postgres_restore_drill.py"')
    cleanup_index = source.index('"scripts/postgres_restore_drill_cleanup.py"')

    assert prepare_index < restore_index < cleanup_index
    assert "finally:" in source[restore_index:cleanup_index]


def test_cleanup_script_bootstraps_project_root_for_direct_execution() -> None:
    source = (ROOT / "scripts" / "postgres_restore_drill_cleanup.py").read_text(encoding="utf-8")
    root_index = source.index("ROOT = Path(__file__).resolve().parents[1]")
    path_index = source.index("sys.path.insert(0, str(ROOT))")
    import_index = source.index("from scripts.postgres_restore_drill import")
    assert root_index < path_index < import_index


def test_restore_drill_finds_runuser_outside_restricted_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    observed: list[str] = []

    def fake_which(name: str, *, path: str) -> str | None:
        assert name == "runuser"
        observed.append(path)
        return "/usr/sbin/runuser" if "/usr/sbin" in path.split(":") else None

    monkeypatch.setattr(prepare.shutil, "which", fake_which)
    assert prepare._runuser_binary() == "/usr/sbin/runuser"
    assert observed
