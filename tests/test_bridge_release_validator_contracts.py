"""Detect malformed and unsafe release fixtures before deployment."""
from pathlib import Path
import pytest
from services.validators import architecture as a, release as r
from services.validators.base import ValidationError


def put(root: Path, name: str, text: str) -> Path:
    path=root/name; path.parent.mkdir(parents=True,exist_ok=True); path.write_text(text); return path


@pytest.fixture
def isolated_tree(tmp_path,monkeypatch):
    monkeypatch.setattr(a,'PROJECT_ROOT',tmp_path)
    monkeypatch.setattr(r,'PROJECT_ROOT',tmp_path)
    return tmp_path


def test_secret_scanner_rejects_token_shape_but_skips_binary_and_venv(isolated_tree):
    root=isolated_tree
    token='123456789'+':'+('x'*30)
    put(root,'.env.local',token)
    put(root,'.venv/secret.txt',token)
    put(root,'payload.bin',token)
    binary=root/'corrupt.txt';binary.write_bytes(b'\xff\xfe')
    assert not a._is_secret_scan_candidate(root)
    assert not a._is_secret_scan_candidate(root/'payload.bin')
    assert not a._is_secret_scan_candidate(root/'.venv/secret.txt')
    with pytest.raises(ValidationError,match=r'\.env.local') as error:
        a.validate_no_embedded_secrets(strict=True)
    assert '.venv' not in str(error.value) and 'payload.bin' not in str(error.value)
    a.validate_no_embedded_secrets(strict=False)
    (root/'.env.local').unlink()
    a.validate_no_embedded_secrets()


@pytest.mark.parametrize('app,required,enabled,release,base,strict,fail',[
    ('dev','0','0','0','',True,False),('prod','0','0','0','',True,False),('prod','0','1','1','',True,False),('prod','0','1','0','',True,True),('dev','1','0','0','',False,False),('dev','1','0','0','http://example.invalid',True,True),('dev','1','0','0','http://example.invalid',False,False),('prod','1','1','0','https://example.invalid',True,False)])
def test_payment_url_gate(monkeypatch,app,required,enabled,release,base,strict,fail):
    for key in ('PAYMENT_PUBLIC_BASE_URL','MESSENGER_PUBLIC_BASE_URL','PUBLIC_BASE_URL','TELEGRAM_WEBHOOK_PUBLIC_BASE_URL','PAYMENT_HTTP_ENABLED','MESSENGER_WEBHOOK_ENABLED'):
        monkeypatch.delenv(key,raising=False)
    for key,value in {'APP_ENV':app,'PAYMENT_PUBLIC_URL_REQUIRED':required,'MESSENGER_WEBHOOK_ENABLED':enabled,'VALIDATOR_RELEASE_MODE':release,'PAYMENT_PUBLIC_BASE_URL':base}.items():monkeypatch.setenv(key,value)
    if fail:
        with pytest.raises(ValidationError): a.validate_public_payment_base_url(strict=strict)
    else: a.validate_public_payment_base_url(strict=strict)
    monkeypatch.setenv('PAYMENT_HTTP_ENABLED','0')
    assert not a._payment_http_enabled()


def test_decision_core_and_duplicate_fsm_deny_distinct_owners(isolated_tree):
    root=isolated_tree; good=put(root,'core/ai/decision_core.py','class DecisionCore: pass\n'); dup=put(root,'runtime/dup.py','class DecisionCore: pass\n'); caller=put(root,'runtime/runner.py','runner.run()\n'); test=put(root,'tests/test_example.py','runner.run()\n'); bad=put(root,'services/bad.py','def broken(')
    a.validate_single_decision_core(py_files=[good,test])
    with pytest.raises(ValidationError,match='exactly one'):a.validate_single_decision_core(py_files=[good,dup])
    a.validate_single_decision_core(strict=False,py_files=[good,dup])
    with pytest.raises(ValidationError,match='bypass'):a.validate_single_decision_core(py_files=[good,caller])
    a.validate_single_decision_core(strict=False,py_files=[good,caller])
    with pytest.raises(ValidationError,match='Syntax error'):a.validate_single_decision_core(py_files=[bad])
    one=put(root,'handlers/a.py','class UserState(StatesGroup): pass\n');two=put(root,'handlers/b.py','class UserState(states.StatesGroup): pass\n');fake=put(root,'tests/test_state.py','class UserState(StatesGroup): pass\n')
    a.validate_no_duplicate_fsm_states(py_files=[one,fake,bad])
    with pytest.raises(ValidationError,match='Duplicate FSM'):a.validate_no_duplicate_fsm_states(py_files=[one,two])
    a.validate_no_duplicate_fsm_states(strict=False,py_files=[one,two])


def test_runtime_network_and_engine_dispatch_lock(isolated_tree):
    root=isolated_tree; safe=put(root,'runtime/safe.py','from services import weather\n'); outside=put(root,'services/effect.py','import socket\n'); bad=put(root,'runtime/bad.py','import socket\nfrom urllib.request import urlopen\nhttp.client.HTTPSConnection()\nsocket.create_connection()\ngetattr(x, "f")()\n'); syntax=put(root,'runtime/syntax.py','def broken(')
    a.validate_runtime_has_no_raw_network(py_files=[safe,outside])
    with pytest.raises(ValidationError,match='Raw network'):a.validate_runtime_has_no_raw_network(py_files=[bad])
    a.validate_runtime_has_no_raw_network(strict=False,py_files=[bad])
    with pytest.raises(ValidationError,match='Syntax error'):a.validate_runtime_has_no_raw_network(py_files=[syntax])
    engine=put(root,'core/engine.py','class Engine:\n def _job_handlers(self): return {}\n async def _execute_job(self,job): return job.job_type\n')
    a.validate_engine_job_dispatch_contract()
    engine.write_text('async def _execute_job(job):\n if job.job_type == "x": return 1\n')
    with pytest.raises(ValidationError,match='registry is missing') as err:a.validate_engine_job_dispatch_contract()
    assert 'branching' in str(err.value)
    a.validate_engine_job_dispatch_contract(strict=False)
    engine.write_text('def broken(')
    with pytest.raises(ValidationError,match='Syntax error'):a.validate_engine_job_dispatch_contract()


def test_release_hygiene_and_compile_do_not_ignore_application_files(isolated_tree,monkeypatch):
    root=isolated_tree; monkeypatch.setenv('VALIDATOR_RELEASE_MODE','0'); monkeypatch.delenv('VALIDATOR_COMPILEALL',raising=False); monkeypatch.delenv('VALIDATOR_SKIP_COMPILEALL',raising=False)
    put(root,'.venv/bad.py','def broken('); put(root,'.env.example','KEY=example'); put(root,'main.py','print(1)')
    r.validate_release_hygiene(); r.validate_compileall()
    assert r._is_under_skipped_dir(root/'.venv/bad.py') and r._is_under_skipped_dir(root.parent/'outside.py')
    db=put(root,'state.db','synthetic'); env=put(root,'.env.local','synthetic'); log=put(root,'runtime.log','synthetic'); pyc=put(root,'main.pyc','synthetic'); pyo=put(root,'main.pyo','synthetic')
    r.validate_release_hygiene(strict=False)
    with pytest.raises(ValidationError,match='Release hygiene failed'):r.validate_release_hygiene()
    monkeypatch.setenv('VALIDATOR_RELEASE_MODE','1');r.validate_release_hygiene(strict=False)
    for p in (db,env,log,pyc,pyo):p.unlink()
    bad=put(root,'bad.py','def broken(')
    with pytest.raises(ValidationError,match='Source compile failed'):r.validate_compileall()
    r.validate_compileall(strict=False);monkeypatch.setenv('VALIDATOR_SKIP_COMPILEALL','1');r.validate_compileall();bad.unlink()
