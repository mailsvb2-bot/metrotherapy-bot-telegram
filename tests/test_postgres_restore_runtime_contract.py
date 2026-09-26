from __future__ import annotations

import subprocess

import pytest

from scripts import postgres_restore_drill as drill


def test_restored_runtime_contract_uses_isolated_restore_database(monkeypatch: pytest.MonkeyPatch) -> None:
    target = "postgresql://metro@127.0.0.1:5432/metrotherapy_restore_drill"
    seen: dict[str, object] = {}

    def fake_run(cmd, *, cwd, env, check, capture_output, text):
        seen["cmd"] = list(cmd)
        seen["cwd"] = cwd
        seen["env"] = dict(env)
        seen["check"] = check
        seen["capture_output"] = capture_output
        seen["text"] = text
        return subprocess.CompletedProcess(cmd, 0, stdout="RESTORE_RUNTIME_CONTRACT_OK\n", stderr="")

    monkeypatch.setattr(drill.subprocess, "run", fake_run)

    drill._validate_restored_runtime_contract(target)

    assert seen["cmd"][0] == drill.sys.executable
    assert target not in seen["cmd"]
    env = seen["env"]
    assert env["METRO_DB_ENGINE"] == "postgres"
    assert env["DATABASE_URL"] == target
    assert env["METRO_DATABASE_URL"] == target
    assert env["LOAD_DOTENV"] == "0"
    assert env["APP_ENV"] == "test"
    assert seen["check"] is False


def test_restored_runtime_contract_fails_closed_on_privacy_or_schema_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd, *, cwd, env, check, capture_output, text):
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="ValidationError: Unmapped user-owned tables: events_keep_snapshot",
        )

    monkeypatch.setattr(drill.subprocess, "run", fake_run)

    with pytest.raises(SystemExit, match="violates runtime/privacy contract"):
        drill._validate_restored_runtime_contract(
            "postgresql://metro@127.0.0.1:5432/metrotherapy_restore_drill"
        )


def test_restore_drill_runs_runtime_contract_before_success(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dump = tmp_path / "backup.dump"
    dump.write_bytes(b"fake")
    target = "postgresql://metro@127.0.0.1:5432/metrotherapy_restore_drill"
    calls: list[str] = []

    monkeypatch.setattr(drill, "_target_url", lambda: target)
    monkeypatch.setattr(drill, "_restore_backup", lambda **_kwargs: calls.append("restore"))
    monkeypatch.setattr(
        drill,
        "_run",
        lambda _cmd, **_kwargs: "\n".join(drill.REQUIRED_TABLES),
    )
    monkeypatch.setattr(
        drill,
        "_validate_restored_runtime_contract",
        lambda value: calls.append("contract:" + value),
    )

    drill.restore_drill(dump_path=dump)

    assert calls == ["restore", "contract:" + target]
    assert "POSTGRES_RESTORE_DRILL_OK" in capsys.readouterr().out
