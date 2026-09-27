from __future__ import annotations

import pytest

from scripts import probe_auto_audio_load_dry_run as load_probe
from services.probe_safety import ProbeMutationAuthorizationRequired


def test_load_probe_rejects_unauthorized_mutation_before_db_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    touched: list[str] = []
    monkeypatch.setattr(load_probe, "init_db", lambda: touched.append("init_db"))

    with pytest.raises(ProbeMutationAuthorizationRequired):
        load_probe.run_load_probe(
            users=1,
            concurrency=1,
            slot="morning",
            allow_live_db_mutation=False,
        )

    assert touched == []


def test_load_probe_runs_workers_in_bounded_isolated_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initialized: list[bool] = []
    calls: list[dict[str, object]] = []

    monkeypatch.setattr(load_probe, "init_db", lambda: initialized.append(True))
    monkeypatch.setenv("AUTO_AUDIO_WORKER_TIMEOUT_SECONDS", "17")

    def fake_isolated_probe(**kwargs: object) -> int:
        calls.append(dict(kwargs))
        return 4

    monkeypatch.setattr(load_probe, "_run_isolated_probe", fake_isolated_probe)

    result = load_probe.run_load_probe(
        users=3,
        concurrency=2,
        slot="evening",
        allow_live_db_mutation=True,
    )

    assert initialized == [True]
    assert result["ok"] is True
    assert result["users"] == 3
    assert result["rows_touched"] == 12
    assert result["worker_timeout_seconds"] == 17
    assert len(calls) == 3
    assert all(call["timeout_seconds"] == 17 for call in calls)
    assert all(call["slot"] == "evening" for call in calls)


def test_main_accepts_scoped_production_gate_authorization(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, object] = {}

    def fake_load_probe(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"ok": True, "probe": "auto_audio_load_dry_run"}

    monkeypatch.setattr(load_probe, "run_load_probe", fake_load_probe)
    monkeypatch.setenv("METRO_PROBE_ALLOW_LIVE_DB_MUTATION", "1")
    monkeypatch.setattr(
        load_probe.sys,
        "argv",
        ["probe_auto_audio_load_dry_run.py", "--users", "2", "--concurrency", "1"],
    )

    assert load_probe.main() == 0
    assert captured["allow_live_db_mutation"] is True
    assert captured["users"] == 2
    assert '"ok": true' in capsys.readouterr().out


def test_main_fails_closed_without_authorization(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("METRO_PROBE_ALLOW_LIVE_DB_MUTATION", raising=False)
    monkeypatch.setattr(load_probe.sys, "argv", ["probe_auto_audio_load_dry_run.py"])
    monkeypatch.setattr(
        load_probe,
        "run_load_probe",
        lambda **_kwargs: (_ for _ in ()).throw(
            ProbeMutationAuthorizationRequired("probe_mutation_authorization_required")
        ),
    )

    assert load_probe.main() == 2
    output = capsys.readouterr().out
    assert '"database_touched": false' in output
    assert "probe_mutation_authorization_required" in output



def test_load_probe_converts_worker_exception_to_bounded_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned: list[int] = []
    monkeypatch.setattr(load_probe, "init_db", lambda: None)
    monkeypatch.setattr(
        load_probe,
        "_run_isolated_probe",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("sensitive database detail")),
    )
    monkeypatch.setattr(load_probe, "_cleanup_failed_worker", lambda user_id: cleaned.append(int(user_id)))

    with pytest.raises(SystemExit, match="AUTO_AUDIO_LOAD_DRY_RUN_FAILED") as exc:
        load_probe.run_load_probe(
            users=1,
            concurrency=1,
            slot="morning",
            allow_live_db_mutation=True,
        )

    message = str(exc.value)
    assert "probe_failure:RuntimeError" in message
    assert "sensitive database detail" not in message
    assert cleaned == [load_probe.BASE_SYNTHETIC_USER_ID]


def test_load_probe_reports_hard_worker_timeout_and_cleans_synthetic_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned: list[int] = []
    monkeypatch.setattr(load_probe, "init_db", lambda: None)
    monkeypatch.setattr(
        load_probe,
        "_run_isolated_probe",
        lambda **_kwargs: (_ for _ in ()).throw(
            load_probe.subprocess.TimeoutExpired(cmd=["probe"], timeout=5)
        ),
    )
    monkeypatch.setattr(load_probe, "_cleanup_failed_worker", lambda user_id: cleaned.append(int(user_id)))

    with pytest.raises(SystemExit, match="probe_failure:TimeoutExpired"):
        load_probe.run_load_probe(
            users=1,
            concurrency=1,
            slot="morning",
            allow_live_db_mutation=True,
        )

    assert cleaned == [load_probe.BASE_SYNTHETIC_USER_ID]


def test_isolated_probe_uses_hard_subprocess_timeout_and_no_schema_reinit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Result:
        returncode = 0
        stdout = '{"ok": true, "rows_touched": 9}\n'
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured.update(kwargs)
        return Result()

    monkeypatch.setattr(load_probe.subprocess, "run", fake_run)

    rows = load_probe._run_isolated_probe(
        user_id=load_probe.BASE_SYNTHETIC_USER_ID,
        slot="morning",
        timeout_seconds=23,
    )

    assert rows == 9
    assert captured["timeout"] == 23
    cmd = captured["cmd"]
    assert "--skip-schema-init" in cmd
    assert "--allow-live-db-mutation" in cmd
    assert "--json" in cmd


def test_isolated_probe_preserves_allowlisted_child_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Result:
        returncode = 1
        stdout = '{"ok": false, "error_code": "probe_invariant:session_user_mismatch"}\n'
        stderr = "secret traceback that must not be surfaced"

    monkeypatch.setattr(load_probe.subprocess, "run", lambda *_args, **_kwargs: Result())

    with pytest.raises(load_probe.IsolatedProbeFailure) as exc:
        load_probe._run_isolated_probe(
            user_id=load_probe.BASE_SYNTHETIC_USER_ID,
            slot="morning",
            timeout_seconds=23,
        )

    assert exc.value.error_code == "probe_invariant:session_user_mismatch"
    assert "secret traceback" not in str(exc.value)


def test_isolated_probe_rejects_untrusted_child_error_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Result:
        returncode = 1
        stdout = '{"ok": false, "error_code": "probe_invariant:secret=must-not-leak"}\n'
        stderr = "postgresql://user:password@example.invalid/db"

    monkeypatch.setattr(load_probe.subprocess, "run", lambda *_args, **_kwargs: Result())

    with pytest.raises(RuntimeError, match="isolated_probe_exit_1") as exc:
        load_probe._run_isolated_probe(
            user_id=load_probe.BASE_SYNTHETIC_USER_ID,
            slot="morning",
            timeout_seconds=23,
        )

    assert "password" not in str(exc.value)
