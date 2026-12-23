from __future__ import annotations

import os
import subprocess
import sys

from scripts import production_gate
from services import storage_legacy_audit


def test_storage_audit_skips_local_virtualenv_variants(tmp_path) -> None:
    venv_dir = tmp_path / ".venv-pr51" / "lib" / "python3.12" / "site-packages" / "vendor"
    venv_dir.mkdir(parents=True)
    (venv_dir / "leaked_sqlite.py").write_text("import sqlite3\nsqlite3.connect('vendor.db')\n", encoding="utf-8")

    project_file = tmp_path / "project_sqlite_probe.py"
    project_file.write_text("import sqlite3\nsqlite3.connect('project.db')\n", encoding="utf-8")

    findings = storage_legacy_audit._find_direct_sqlite_connects(tmp_path)

    assert [item.path for item in findings] == ["project_sqlite_probe.py"]


def test_production_gate_restore_target_reads_env_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("METRO_RESTORE_DRILL_DATABASE_URL", raising=False)
    monkeypatch.delenv("RESTORE_DATABASE_URL", raising=False)
    env_file = tmp_path / "metrotherapy.env"
    env_file.write_text("RESTORE_DATABASE_URL='postgresql://restore-user:secret@127.0.0.1:5432/metrotherapy_restore'\n", encoding="utf-8")

    gate_env = production_gate._merged_env(env_file)

    assert production_gate._restore_target_configured(gate_env)
    assert not production_gate._restore_target_configured({})


def test_production_gate_children_do_not_mutate_sealed_dependency_tree(tmp_path, monkeypatch) -> None:
    # Exercise the actual child launcher against a writable synthetic dependency
    # tree (root can write through mode bits in production). No DB or network.
    dependency = tmp_path / "sealed_dependency.py"
    dependency.write_text("VALUE = 17\n", encoding="utf-8")
    env_file = tmp_path / "metrotherapy.env"
    env_file.write_text("RESTORE_DATABASE_URL=fixture\nPYTHONDONTWRITEBYTECODE=0\n", encoding="utf-8")
    monkeypatch.setattr(production_gate, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["production_gate.py", "--env-file", str(env_file)])
    calls = []
    real_run = production_gate._run

    def isolated_run(cmd, *, env):
        calls.append(cmd)
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        real_run([sys.executable, "-c", "import sealed_dependency; assert sealed_dependency.VALUE == 17"], env=env)

    monkeypatch.setattr(production_gate, "_run", isolated_run)
    assert production_gate.main() == 0
    assert len(calls) == 7
    assert not list(tmp_path.rglob("*.pyc"))


def test_payment_reconciliation_import_has_no_messenger_package_cycle() -> None:
    env = os.environ.copy()
    env.setdefault("LOAD_DOTENV", "0")
    completed = subprocess.run(
        [sys.executable, "-c", "import services.payments.reconciliation; print('ok')"],
        cwd=os.getcwd(),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.strip() == "ok"
