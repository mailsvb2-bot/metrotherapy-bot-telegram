from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import rehearse_rollback_schema as rehearsal


def test_rehearsal_uses_new_disposable_database_and_own_release_modules(monkeypatch, tmp_path):
    calls=[]
    previous=tmp_path/("a"*40)
    candidate=tmp_path/("b"*40)
    previous.mkdir()
    candidate.mkdir()
    monkeypatch.setenv("METRO_DB_ENGINE","postgres")
    monkeypatch.setenv("DATABASE_URL","postgresql://fixture@localhost/production")
    monkeypatch.setenv("PYTHONPATH","untrusted")
    monkeypatch.setattr(rehearsal.secrets,"token_hex",lambda _: "c"*24)
    name="metrotherapy_rollback_test_"+"c"*24
    target="postgresql://fixture@localhost/"+name
    monkeypatch.setattr(rehearsal,"prepare_drill_db",lambda **kw:
        SimpleNamespace(ok=True,created=True,existed=False,target_db=kw["target_db"],target_url=target))
    def run(release, env, *, validate, stage):
        assert env["DATABASE_URL"] == env["METRO_DATABASE_URL"] == target
        assert env["METRO_ROLLBACK_REHEARSAL_DB"]==name
        assert "PYTHONPATH" not in env
        assert env["VALIDATOR_STRICT"]=="1"
        calls.append((release,validate,stage))
    monkeypatch.setattr(rehearsal,"_run_release",run)
    monkeypatch.setattr(rehearsal,"_runuser_binary",lambda:"runuser")
    def cleanup(cmd, **kwargs):
        assert cmd==["runuser","-u","postgres","--","dropdb","--",name]
        calls.append(("cleanup",False,""))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(rehearsal.subprocess,"run",cleanup)
    rehearsal.rehearse(previous,candidate)
    assert calls==[(previous,False,"previous_schema"),(candidate,False,"candidate_expansion"),
                   (previous,True,"previous_strict_startup"),("cleanup",False,"")]


def test_rehearsal_never_reuses_existing_drill_database(monkeypatch,tmp_path):
    monkeypatch.setenv("METRO_DB_ENGINE","postgres")
    monkeypatch.setattr(rehearsal,"prepare_drill_db",lambda **kw:
        SimpleNamespace(ok=True,created=False,existed=True,target_db=kw["target_db"],target_url="postgresql://fixture@localhost/old"))
    monkeypatch.setattr(rehearsal.subprocess,"run",lambda *_a,**_kw:pytest.fail("existing DB must never be touched"))
    with pytest.raises(RuntimeError,match="newly created"):
        rehearsal.rehearse(tmp_path,tmp_path)


def test_wrong_target_never_enters_migration_and_owned_db_cleanup_still_runs(monkeypatch,tmp_path):
    monkeypatch.setenv("METRO_DB_ENGINE","postgres")
    monkeypatch.setattr(rehearsal,"prepare_drill_db",lambda **kw:
        SimpleNamespace(ok=True,created=True,existed=False,target_db=kw["target_db"],target_url="postgresql://fixture@localhost/production"))
    monkeypatch.setattr(rehearsal,"_run_release",lambda *_a,**_kw:pytest.fail("wrong database"))
    monkeypatch.setattr(rehearsal,"_runuser_binary",lambda:"runuser")
    def cleanup(cmd,**kwargs):
        assert cmd[-1].startswith("metrotherapy_rollback_test_")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(rehearsal.subprocess,"run",cleanup)
    with pytest.raises(RuntimeError,match="target mismatch"):
        rehearsal.rehearse(tmp_path,tmp_path)


def test_rehearsal_identity_precedes_init_and_strict_previous_validator():
    code=rehearsal._SCHEMA_ENTRY
    assert code.index("SELECT current_database()") < code.index("init_db()")
    assert "validate_all(strict=True)" in code
    src=(Path(__file__).resolve().parents[1]/"scripts/immutable_deploy.sh").read_text()
    stage=src.index('CANDIDATE_DIR="$RELEASES_DIR/$NEW_SHA"')
    assert src.index("isolated expanded-schema rollback rehearsal",stage)<src.index('validate_candidate_and_expand_schema "$CANDIDATE_DIR"',stage)
    assert "cd \"$release\"" in src
    assert src.index("previous release read-only rollback privacy gate")<src.index('"$RELEASE_MANAGER" rollback')
