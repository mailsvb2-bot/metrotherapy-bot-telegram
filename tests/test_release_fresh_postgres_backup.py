from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import postgres_backup as backup
from scripts import postgres_restore_drill as drill
from scripts import post_deploy_verify as verify
from scripts import production_gate as gate


def test_exact_fresh_backup_and_old_retention(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(backup, "_database_url", lambda: "postgresql://fixture@localhost/fixture_db")
    monkeypatch.setattr(backup, "_required_bin", lambda *_args, **_kwargs: "pg_dump")
    older = tmp_path / "prior_daily.dump"
    older.write_bytes(b"old schema")
    paths = []

    def fake_dump(command, **_kwargs):
        partial = Path(command[command.index("--file") + 1])
        assert partial.suffix == ".partial"
        assert partial.stat().st_mode & 0o777 == 0o600
        # No partial is advertised to the current restore selector.
        assert drill.latest_backup(backup_dir=tmp_path) != partial
        partial.write_bytes(b"expanded schema")
        paths.append(partial)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(backup.subprocess, "run", fake_dump)
    env_file = tmp_path / "isolated.env"
    env_file.write_text("")
    monkeypatch.setattr(sys, "argv", ["postgres_backup.py", "--env-file", str(env_file), "--backup-dir", str(tmp_path), "--keep", "0", "--json"])
    assert backup.main() == 0
    receipt = json.loads(capsys.readouterr().out)
    fresh = Path(receipt["path"])
    # A later unrelated snapshot cannot redirect this exact proof.
    (tmp_path / "concurrent.dump").write_bytes(b"other schema")
    assert verify._fresh_backup_restore_args(receipt) == [str(fresh)]
    assert fresh.read_bytes() == b"expanded schema"
    assert older.read_bytes() == b"old schema"
    assert fresh.stat().st_mode & 0o777 == 0o600
    assert not paths[0].exists()
    second = backup.create_backup(backup_dir=tmp_path)
    assert second != fresh and fresh.exists() and older.exists()


def test_failed_pg_dump_never_publishes_or_prunes(monkeypatch, tmp_path):
    monkeypatch.setattr(backup, "_database_url", lambda: "postgresql://fixture@localhost/fixture_db")
    monkeypatch.setattr(backup, "_required_bin", lambda *_args, **_kwargs: "pg_dump")
    existing = tmp_path / "old.dump"
    existing.write_bytes(b"old")

    def fail(command, **_kwargs):
        Path(command[command.index("--file") + 1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="fault")

    monkeypatch.setattr(backup.subprocess, "run", fail)
    with pytest.raises(SystemExit, match="POSTGRES_BACKUP_FAILED"):
        backup.create_backup(backup_dir=tmp_path)
    assert list(tmp_path.iterdir()) == [existing]


def test_fresh_receipt_rejects_missing_or_changed_file(tmp_path):
    path = tmp_path / "fresh.dump"
    path.write_bytes(b"abc")
    with pytest.raises(SystemExit, match="receipt"):
        verify._fresh_backup_restore_args({"path": str(path), "size_bytes": 4})
    path.unlink()
    with pytest.raises(SystemExit, match="receipt"):
        verify._fresh_backup_restore_args({"path": str(path), "size_bytes": 3})


def test_production_gate_requires_exact_fresh_snapshot(monkeypatch, tmp_path):
    env_file = tmp_path / "test.env"
    env_file.write_text("RESTORE_DATABASE_URL=fixture\n")
    monkeypatch.setattr(sys, "argv", ["production_gate.py", "--env-file", str(env_file)])
    calls = []
    monkeypatch.setattr(gate, "_run", lambda cmd, **_kwargs: calls.append(cmd))
    assert gate.main() == 0
    verify_call = next(cmd for cmd in calls if cmd[1] == "scripts/post_deploy_verify.py")
    for flag in ("--require-disaster-recovery-green", "--restore-drill", "--fresh-restore-drill"):
        assert flag in verify_call


def test_manual_gate_stage_journal_never_contains_untrusted_output(monkeypatch, tmp_path):
    emitted = []
    monkeypatch.setattr(gate, "ROOT", tmp_path / ("a" * 40))
    monkeypatch.setattr(gate.sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "syslog", SimpleNamespace(
        LOG_PID=1, LOG_INFO=2, openlog=lambda *_args: None,
        syslog=lambda _level, message: emitted.append(message),
    ))
    gate._print_clean_output("==> postgres release backup\nsecret-token\n==> postgres restore drill\ntraceback secret\n==> unknown SECRET\n")
    gate._record_stage("postgres_restore_drill", "exit_1")
    gate._record_stage("untrusted", "started")
    gate._record_stage("postgres_restore_drill", "secret")
    assert emitted == [
        f"release={'a' * 40} stage=postgres_release_backup state=reached",
        f"release={'a' * 40} stage=postgres_restore_drill state=reached",
        f"release={'a' * 40} stage=postgres_restore_drill state=exit_1",
    ]
