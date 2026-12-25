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
    assert 'bash "$SOURCE_DIR/scripts/check_release_runtime_compatibility.sh" "$release"' in src
    assert ":(exclude)scripts/check_release_runtime_compatibility.sh" in src
    assert src.index("previous release read-only rollback privacy gate")<src.index('"$RELEASE_MANAGER" rollback')

def test_canonical_checker_loads_authoritative_env_and_exact_previous_modules(tmp_path):
    import os
    import subprocess
    import sys

    release=tmp_path/"old-release"
    for folder in (".venv/bin","core","services/db/schema"):
        (release/folder).mkdir(parents=True,exist_ok=True)
    (release/".venv/bin/python").symlink_to(sys.executable)
    event=tmp_path/"events"
    common="import os; from pathlib import Path; log=Path(os.environ['TEST_EVENTS'])\n"
    def module(path, body):
        (release/path).write_text(common+body)
    module("main.py",'with log.open("a") as out: out.write("main\\n")\n')
    module("core/startup_checks.py","""def run_startup_checks(root):
    assert root == Path.cwd()
    assert os.environ["LOAD_DOTENV"]=="0"
    assert "PYTHONPATH" not in os.environ
    with log.open("a") as out: out.write("startup\\n")
""")
    module("services/schema.py","""def init_db():
    with log.open("a") as out: out.write("migration\\n")
""")
    module("services/validator.py","""def validate_prod_guardrails(strict):
    assert strict and os.environ["APP_ENV"]=="prod"
    assert all(os.environ[k]=="1" for k in ("VALIDATOR_RELEASE_MODE","VALIDATOR_STRICT","VALIDATOR_GUARDRAILS_STRICT"))
    with log.open("a") as out: out.write("guard\\n")
def validate_all(strict):
    assert strict
    if os.environ.get("FAIL_PRIVACY")=="1":
        raise RuntimeError("privacy_manifest_invalid")
    with log.open("a") as out: out.write("strict\\n")
""")
    module("services/db/schema/readiness.py","""def schema_readiness():
    with log.open("a") as out: out.write("ready\\n")
    return os.environ.get("FAIL_READINESS")!="1", "fixture"
""")
    poison=tmp_path/"poison"
    poison.mkdir()
    (poison/"main.py").write_text("raise RuntimeError('wrong source imported')")
    envfile=tmp_path/"metro.env"
    envfile.write_text(f"APP_ENV=prod\nPYTHONPATH={poison}\nLOAD_DOTENV=1\nVALIDATOR_RELEASE_MODE=0\n")
    checker=Path(__file__).resolve().parents[1]/"scripts/check_release_runtime_compatibility.sh"
    env=os.environ | {"METROTHERAPY_ENV_FILE":str(envfile),"METRO_WRITABLE_ROOT":str(tmp_path/"state"),
        "TEST_EVENTS":str(event),"PYTHONPATH":str(poison)}
    def run(**changes):
        return subprocess.run(["bash",str(checker),str(release)],env=env|changes,
            capture_output=True,text=True,timeout=10)
    success=run()
    assert success.returncode==0,success.stderr
    assert "RELEASE_RUNTIME_COMPATIBILITY_OK" in success.stdout
    assert event.read_text().splitlines()==["main","guard","startup","migration","strict","ready"]
    privacy=run(FAIL_PRIVACY="1")
    assert privacy.returncode!=0 and "privacy_manifest_invalid" in privacy.stderr
    assert "RELEASE_RUNTIME_COMPATIBILITY_OK" not in privacy.stdout
    readiness=run(FAIL_READINESS="1")
    assert readiness.returncode!=0 and "schema readiness failed" in readiness.stderr
    assert "RELEASE_RUNTIME_COMPATIBILITY_OK" not in readiness.stdout

def test_previous_schema_success_marker_requires_checker_and_seal_validation(tmp_path):
    import os
    import subprocess

    src=(Path(__file__).resolve().parents[1]/"scripts/immutable_deploy.sh").read_text()
    start=src.index("verify_previous_release_on_expanded_schema() {")
    end=src.index("\n}\n",start)+3
    helper=src[start:end]
    fixture="""
run_bounded() { return "$CHECKER_RC"; }
validate_release() { return "$SEAL_RC"; }
SOURCE_DIR=/fixture; RUNTIME_ROOT=/fixture/runtime; ENV_FILE=/fixture/env; SCHEMA_COMPAT_TIMEOUT_SECONDS=5
"""+helper+'verify_previous_release_on_expanded_schema "/fixture/old"'
    for checker,seal,expected in ((0,0,0),(1,0,1),(0,2,2)):
        result=subprocess.run(["bash","-c",fixture],env=os.environ|{"CHECKER_RC":str(checker),"SEAL_RC":str(seal)},
                              capture_output=True,text=True,timeout=5)
        assert result.returncode==expected
        assert ("PREVIOUS_RELEASE_EXPANDED_SCHEMA_OK" in result.stdout)==(expected==0)


@pytest.mark.parametrize(("output", "expected"), [
    ("RuntimeError: privacy_manifest_invalid:unknown=growth_funding_requests|invalid=users:undeclared_ownership_columns=actor_id",
     "privacy_manifest_invalid:unknown=growth_funding_requests|invalid=users:undeclared_ownership_columns=actor_id"),
    ("privacy_manifest_invalid:unknown=postgresql://fixture:secret@localhost/db", "privacy_manifest_invalid"),
    ("privacy_manifest_invalid:unknown=" + "a" * 2049, "privacy_manifest_invalid"),
    ("unrelated child failure", "strict_schema_startup_failed"),
])
def test_privacy_failure_reason_is_bounded_and_structured(output, expected):
    assert rehearsal._privacy_failure_reason(output) == expected
