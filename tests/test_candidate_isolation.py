from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_candidate_isolation import IsolationError, _parse_candidate, validate_isolation


@pytest.fixture
def isolated_env(tmp_path):
    root = tmp_path / "isolated-stage"
    keys = ("BOT_TOKEN", "TELEGRAM_BOT_USERNAME", "MAX_BOT_TOKEN", "MAX_BOT_NAME", "MAX_WEBHOOK_SECRET", "VK_GROUP_TOKEN", "VK_GROUP_ID", "VK_SECRET", "HEALTHCHECK_DIAGNOSTICS_TOKEN")
    stage = {key: f"test-{key}" for key in keys}
    prod = {key: f"prod-{key}" for key in keys}
    stage.update(BOT_TOKEN="111:stage-bot", VK_GROUP_ID="123456")
    prod.update(BOT_TOKEN="222:prod-bot", VK_GROUP_ID="654321")
    stage.update({"APP_ENV": "stage", "METRO_CANDIDATE_PROOF_ENABLED": "1", "METRO_DB_ENGINE": "postgres", "DATABASE_URL": "postgresql://test:test@localhost/test_db?sslmode=disable", "VK_CONFIRMATION_TOKEN": "stage-value", "TELEGRAM_TRANSPORT": "polling", "TELEGRAM_WEBHOOK_ENABLED": "0", "MESSENGER_PUBLIC_BASE_URL": "https://stage.example.test", "HEALTHCHECK_PORT": "18082", "MESSENGER_WEBHOOK_PORT": "18081", "METRO_CANDIDATE_PROOF_ACTORS": '{"telegram":["1"],"vk":["2"],"max":["3"]}'})
    prod.update({"APP_ENV": "prod", "DATABASE_URL": "postgresql://prod:prod@localhost/prod_db", "MESSENGER_PUBLIC_BASE_URL": "https://prod.example.test"})
    for key in ("METRO_WRITABLE_ROOT", "METRO_DATA_DIR", "METRO_LOGS_DIR", "METRO_RUNTIME_ROOT", "MPLCONFIGDIR", "LOG_PATH", "METRO_DB_PATH"):
        stage[key] = str(root / key.lower())
    for key in ("PAYMENT_HTTP_ENABLED", "TELEGRAM_STARS_ENABLED", "AI_ENABLED", "PREWARM_ENABLED"):
        stage[key] = "0"
    for key in ("MESSENGER_WEBHOOK_ENABLED", "VK_WEBHOOK_ENABLED", "MAX_WEBHOOK_ENABLED", "HEALTHCHECK_ENABLED"):
        stage[key] = "1"
    for key in ("HEALTHCHECK_HOST", "MESSENGER_WEBHOOK_HOST"):
        stage[key] = "127.0.0.1"
    return stage, prod, root


def test_isolated_config_can_pass_without_network_or_mutating_production(isolated_env):
    stage, prod, root = isolated_env
    validate_isolation(stage, prod, root)


@pytest.mark.parametrize("key,value", [
    ("APP_ENV", "prod"), ("DATABASE_URL", "postgresql://other:pw@localhost/prod_db"),
    ("DATABASE_URL", "postgresql://prod:pw@localhost/other_db"),
    ("DATABASE_URL", "postgresql://test:pw@localhost/test_db?dbname=prod_db"),
    ("BOT_TOKEN", "222:rotated-secret"), ("MAX_BOT_NAME", "@prod-MAX_BOT_NAME"),
    ("VK_GROUP_ID", "0654321"), ("TELEGRAM_BOT_TOKEN", "wrong-token"),
    ("METRO_DATA_DIR", "/var/lib/metrotherapy/state/data"),
    ("METRO_DB_PATH", "/var/lib/metrotherapy/data.db"),
    ("HEALTHCHECK_PORT", "8082"), ("MESSENGER_WEBHOOK_PORT", "18082"),
    ("MESSENGER_PUBLIC_BASE_URL", "https://prod.example.test/candidate"),
    ("PAYMENT_HTTP_ENABLED", "1"), ("TELEGRAM_STARS_ENABLED", "1"), ("AI_ENABLED", "1"),
    ("YOOKASSA_SECRET_KEY", "paid"), ("VK_ADS_TOKEN", "paid"),
    ("METRO_CANDIDATE_PROOF_ACTORS", '{"telegram":["*"],"vk":["2"],"max":["3"]}'),
])
def test_candidate_refuses_shared_identity_money_and_unverified_target(isolated_env, key, value):
    stage, prod, root = isolated_env
    stage[key] = value
    with pytest.raises(IsolationError):
        validate_isolation(stage, prod, root)


def test_private_env_rejects_duplicate_values_and_interpolation(tmp_path):
    config = tmp_path / "stage.env"
    config.write_text('APP_ENV=stage\nMETRO_CANDIDATE_PROOF_ACTORS=\'{"vk":["123"]}\'\n')
    config.chmod(0o600)
    assert _parse_candidate(config)["APP_ENV"] == "stage"
    config.write_text("APP_ENV=stage\nAPP_ENV=prod\n")
    with pytest.raises(IsolationError, match="duplicate"):
        _parse_candidate(config)
    config.write_text("APP_ENV=${APP_ENV}\n")
    with pytest.raises(IsolationError, match="interpolate"):
        _parse_candidate(config)
    config.write_text("APP_ENV=stage\n")
    config.chmod(0o644)
    with pytest.raises(IsolationError, match="private"):
        _parse_candidate(config)


def test_existing_symlink_to_production_is_rejected(isolated_env, tmp_path):
    stage, prod, root = isolated_env
    root.mkdir()
    prod_state = tmp_path / "prod-state"
    prod_state.mkdir()
    prod["METRO_WRITABLE_ROOT"] = str(prod_state)
    bad = root / "bad"
    bad.symlink_to(prod_state, target_is_directory=True)
    stage["METRO_DATA_DIR"] = str(bad)
    with pytest.raises(IsolationError, match="escapes"):
        validate_isolation(stage, prod, root)


def test_older_production_identity_can_use_observed_max_link_and_fresh_health_secret(isolated_env):
    stage, prod, root = isolated_env
    prod.pop("MAX_BOT_NAME")
    prod.pop("HEALTHCHECK_DIAGNOSTICS_TOKEN")
    prod["MAX_BOT_LINK_BASE"] = "https://max.ru/livedemo"
    stage["MAX_BOT_LINK_BASE"] = "https://max.ru/isolated-test"
    validate_isolation(stage, prod, root)
    stage["MAX_BOT_LINK_BASE"] = prod["MAX_BOT_LINK_BASE"] + "?start=other"
    with pytest.raises(IsolationError, match="MAX link"):
        validate_isolation(stage, prod, root)

@pytest.mark.parametrize("kind", ["good", "ordinary", "shared-database", "shared-health", "other-bot", "other-callback", "advertising-key", "second-actor", "lease-escape"])
def test_same_bot_maintenance_configuration_is_separate_from_independent_stage(isolated_env, kind):
    from scripts.prepare_exclusive_candidate import make_environment

    _, prod, root = isolated_env
    prod["GROWTH_YANDEX_TOKEN"] = "commercial-fixture-never-copy"
    actors = {"telegram": ["11"], "vk": ["12"], "max": ["13"]}
    stage = make_environment(prod, root=root, database_url="postgresql://test:test@localhost/test_db",
                             actors=actors, vk_confirmation="fixture-confirmation", health_port=18082)
    assert stage["BOT_TOKEN"] == prod["BOT_TOKEN"]
    assert stage["PAYMENT_HTTP_ENABLED"] == "0" and "GROWTH_YANDEX_TOKEN" not in stage
    if kind == "shared-database":
        stage["DATABASE_URL"] = prod["DATABASE_URL"]
    if kind == "shared-health":
        stage["HEALTHCHECK_PORT"] = "8082"
    if kind == "other-bot":
        stage["MAX_BOT_TOKEN"] = "different"
    if kind == "other-callback":
        stage["MESSENGER_PUBLIC_BASE_URL"] = "https://stage.example.test"
    if kind == "advertising-key":
        stage["GROWTH_YANDEX_TOKEN"] = "commercial-fixture"
    if kind == "second-actor":
        stage["METRO_CANDIDATE_PROOF_ACTORS"] = '{"telegram":["11","99"],"vk":["12"],"max":["13"]}'
    if kind == "lease-escape":
        stage["METRO_CANDIDATE_LEASE_PATH"] = "/var/lib/metrotherapy/lease.json"
    if kind == "good":
        validate_isolation(stage, prod, root, exclusive_reuse=True)
    else:
        with pytest.raises(IsolationError):
            validate_isolation(stage, prod, root, exclusive_reuse=kind != "ordinary")


def test_only_one_verified_admin_is_eligible_for_same_bot_trial():
    from scripts.prepare_exclusive_candidate import select_actor

    one = [(101, "telegram", "11"), (101, "vk", "12"), (101, "max", "13")]
    assert select_actor(one + [(102, "telegram", "21")]) == (101, {"telegram": ["11"], "vk": ["12"], "max": ["13"]})
    for invalid in (one[:2], one + [(102, "telegram", "21"), (102, "vk", "22"), (102, "max", "23")]):
        with pytest.raises(IsolationError):
            select_actor(invalid)


@pytest.mark.parametrize("kind", ["valid", "stale", "outside", "wrong-generation", "mutated", "wrong-sha", "writable", "symlink-marker", "unowned", "current-loop", "current-missing"])
def test_recovery_generation_requires_running_current_and_full_release_proof(tmp_path, monkeypatch, kind):
    import hashlib
    import json
    from types import SimpleNamespace
    from scripts import check_candidate_isolation as isolation, immutable_release

    runtime = tmp_path / "runtime"
    parent = runtime / "recovery-releases" / "generation-rebuild-bbff.Lnv2BV"
    if kind == "outside":
        parent = tmp_path / "outside" / "generation-rebuild-bbff.Lnv2BV"
    if kind == "wrong-generation":
        parent = runtime / "recovery-releases" / "untrusted"
    release = parent / ("a" * 40)
    executable = release / ".venv" / "bin" / "python"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    (release / "main.py").write_text("validated")
    lock = release / "requirements.txt"
    lock.write_text("pinned\n")
    marker = release / ".release.json"
    marker.write_text(json.dumps({"sha": "a" * 40, "built_at_utc": "2026-12-23T00:00:00Z",
        "lock_file": "requirements.txt", "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
        "tree_sha256": immutable_release.release_tree_sha256(release)}))
    marker.chmod(0o444)
    runtime.mkdir(exist_ok=True)
    current = runtime / "current"
    current.symlink_to(current if kind == "current-loop" else tmp_path if kind == "stale" else release)
    if kind == "current-missing":
        current.unlink()
    # Simulate root ownership in non-root CI; actual file layout, permission
    # bits, marker, link and full release digest are exercised by the owner.
    original_lstat = Path.lstat
    def owned(path):
        info = original_lstat(path)
        return SimpleNamespace(st_uid=1000 if kind == "unowned" and path == parent else 0,
                               st_mode=info.st_mode, st_size=info.st_size)
    monkeypatch.setattr(Path, "lstat", owned)
    if kind == "mutated":
        (release / "main.py").write_text("changed")
    if kind == "wrong-sha":
        marker.chmod(0o644)
        marker.write_text(json.dumps({"sha": "b" * 40}))
    if kind == "writable":
        parent.chmod(0o777)
    if kind == "symlink-marker":
        saved = release / "saved-marker"
        marker.rename(saved)
        marker.symlink_to(saved)
    if kind == "valid":
        isolation._verify_running_release(release, runtime)
    else:
        with pytest.raises(IsolationError, match="canonical immutable"):
            isolation._verify_running_release(release, runtime)


@pytest.mark.parametrize('state', ['same', 'foreign_activity', 'changed_actor', 'database_unavailable'])
def test_exclusive_preflight_revalidates_current_actor_scope(isolated_env, tmp_path, monkeypatch, capsys, state):
    import sys
    from scripts import check_candidate_isolation as isolation, prepare_exclusive_candidate as prepare

    _, prod, root = isolated_env
    actors = {'telegram': ['11'], 'vk': ['12'], 'max': ['13']}
    stage = prepare.make_environment(prod, root=root, database_url='postgresql://test:test@localhost/test_db',
                                     actors=actors, vk_confirmation='fixture-confirmation', health_port=18082)
    config = tmp_path / 'candidate.env'
    prepare.write_environment(config, stage)
    monkeypatch.setattr(isolation, '_process_environment', lambda pid: prod)
    calls = []

    def current_scope(observed_prod):
        calls.append(observed_prod)
        if state == 'foreign_activity':
            raise IsolationError('another account has been active during the last 24 hours')
        if state == 'database_unavailable':
            raise RuntimeError('private database connection detail')
        if state == 'changed_actor':
            return {**actors, 'vk': ['99']}
        return actors

    monkeypatch.setattr(prepare, 'read_designated_actor', current_scope)
    monkeypatch.setattr(sys, 'argv', ['check_candidate_isolation', '--production-pid', '123',
                                    '--candidate-env', str(config), '--candidate-root', str(root), '--exclusive-reuse'])
    assert isolation.main() == (0 if state == 'same' else 2)
    assert calls == [prod]
    result = capsys.readouterr().out
    assert 'private database connection detail' not in result
    assert ('EXCLUSIVE_CANDIDATE_CONFIGURATION_OK' in result) == (state == 'same')


@pytest.mark.parametrize('foreign_activity', [False, True])
def test_prepare_actor_scope_is_read_only_and_exact(monkeypatch, foreign_activity):
    from unittest.mock import MagicMock
    import psycopg
    from scripts.prepare_exclusive_candidate import read_designated_actor

    conn = MagicMock()
    curs = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
    curs.fetchall.return_value = [(101,'telegram','11'), (101,'vk','12'), (101,'max','13')]
    curs.fetchone.return_value = (foreign_activity,)
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(psycopg,'connect',connect)
    prod = {'DATABASE_URL':'postgresql://test:test@localhost/test_db','ADMIN_IDS':'101'}
    if foreign_activity:
        with pytest.raises(IsolationError, match='another account'):
            read_designated_actor(prod)
    else:
        assert read_designated_actor(prod) == {'telegram':['11'],'vk':['12'],'max':['13']}
    assert 'default_transaction_read_only=on' in connect.call_args.kwargs['options']
    assert curs.execute.call_args_list[0].args[0] == 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'
    assert curs.execute.call_args_list[-1].args[1][1:] == ('11','12','13',101)


def _replay_approval_payload():
    import hashlib
    import json

    record = {"action": "message_new", "changed": False, "event_key_hash": "a" * 16,
              "normalized_len": 5, "raw_len": 5}
    digest = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    return {"mode": "owner-vk-replay-history", "production_pid": 123,
            "candidate_sha": "b" * 40, "issued_at": 1000, "expires_at": 1400,
            "actor": 99, "event_ids": [5, 6, 7], "event_key_hash": "a" * 16,
            "payload_sha256": digest}, record


@pytest.mark.parametrize("field,value", [("production_pid", 124), ("candidate_sha", "c" * 40),
    ("issued_at", 1101), ("expires_at", 1100), ("expires_at", 2801), ("actor", True),
    ("event_ids", [5, 5]), ("event_ids", [5]), ("event_ids", [6, 5]),
    ("event_key_hash", "short"), ("payload_sha256", "d" * 16), ("extra", True)])
def test_exact_owner_vk_replay_approval_rejects_wrong_scope(field, value):
    from scripts.prepare_exclusive_candidate import _approval_from_payload
    approval, _ = _replay_approval_payload()
    assert _approval_from_payload(approval, production_pid=123, sha="b" * 40, now=1100).event_ids == (5, 6, 7)
    with pytest.raises(IsolationError):
        _approval_from_payload({**approval, field: value}, production_pid=123, sha="b" * 40, now=1100)


@pytest.mark.parametrize("kind", ["matching", "missing", "wrong-user", "wrong-source", "wrong-type",
    "wrong-name", "different-payload", "different-meta", "linked", "new-unapproved-event"])
def test_owner_vk_replay_approval_only_excludes_exact_historical_ingress_rows(kind):
    from unittest.mock import MagicMock
    from scripts.prepare_exclusive_candidate import _approval_from_payload, read_actor_scope

    data, record = _replay_approval_payload()
    approval = _approval_from_payload(data, production_pid=123, sha="b" * 40, now=1100)
    actors = [(101, "telegram", "11"), (101, "vk", "12"), (101, "max", "13")]
    event = "messenger_payload_normalized"
    rows = [(i, 99, event, event, "vk", record, record) for i in [5, 6, 7]]
    if kind == "missing":
        rows.pop()
    mutations = {"wrong-user": (1, 100), "wrong-source": (4, "max"), "wrong-type": (3, "payment"),
                 "wrong-name": (2, "payment"), "different-payload": (5, {**record, "raw_len": 6}),
                 "different-meta": (6, {**record, "raw_len": 7})}
    if kind in mutations:
        col, value = mutations[kind]
        row = list(rows[-1]); row[col] = value; rows[-1] = tuple(row)
    cur = MagicMock()
    cur.fetchall.side_effect = [actors, rows]
    cur.fetchone.side_effect = [(kind == "linked",), (kind == "new-unapproved-event",)]
    if kind == "matching":
        assert read_actor_scope(cur, [101], "2026-01-02T00:00:00", approval) == {"telegram": ["11"], "vk": ["12"], "max": ["13"]}
        assert cur.execute.call_args.args[1][-1] == [5, 6, 7]
        assert "id <> ALL(%s)" in cur.execute.call_args.args[0]
    else:
        with pytest.raises(IsolationError):
            read_actor_scope(cur, [101], "2026-01-02T00:00:00", approval)


@pytest.mark.skipif(__import__('os').name != 'posix', reason='root-controlled maintenance is a Linux server operation')
@pytest.mark.parametrize('kind', ['valid', 'world-readable', 'not-root', 'symlink', 'wrong-path', 'duplicate', 'expired', 'wrong-release'])
def test_root_controlled_owner_replay_file(tmp_path, monkeypatch, kind):
    import json
    import os
    from types import SimpleNamespace
    from core import release_identity
    from scripts import prepare_exclusive_candidate as prepare

    guard = tmp_path / 'guard'; guard.mkdir(mode=0o700)
    path = guard / 'owner-vk-replay-approval.json'
    data, _ = _replay_approval_payload()
    if kind == 'expired':
        data['expires_at'] = 1100
    raw = json.dumps(data)
    if kind == 'duplicate':
        raw = raw[:-1] + ', "actor":99}'
    if kind == 'symlink':
        other = guard / 'other.json'; other.write_text(raw); other.chmod(0o600); path.symlink_to(other)
    else:
        path.write_text(raw); path.chmod(0o644 if kind == 'world-readable' else 0o600)
    real_fstat = os.fstat
    def fstat(fd):
        info = real_fstat(fd)
        return SimpleNamespace(st_uid=1000 if kind == 'not-root' else 0, st_mode=info.st_mode,
                               st_size=info.st_size, st_nlink=info.st_nlink)
    monkeypatch.setattr(prepare.os, 'fstat', fstat)
    monkeypatch.setattr(prepare, 'time', lambda:1100)
    monkeypatch.setattr(release_identity, 'read_release_identity', lambda p: 'c'*40 if kind == 'wrong-release' else 'b'*40)
    if kind == 'valid':
        assert prepare.read_owner_vk_replay(path, root=tmp_path, production_pid=123).event_ids == (5,6,7)
    else:
        with pytest.raises((IsolationError, OSError)):
            prepare.read_owner_vk_replay(path if kind != 'wrong-path' else guard/'other.json', root=tmp_path, production_pid=123)


def test_pre_stop_preflight_reloads_the_same_exact_approval_without_expanding_ingress(isolated_env, tmp_path, monkeypatch, capsys):
    import sys
    from scripts import check_candidate_isolation as isolation, prepare_exclusive_candidate as prepare

    _, prod, root = isolated_env
    actors = {'telegram':['11'], 'vk':['12'], 'max':['13']}
    data, _ = _replay_approval_payload()
    approval = prepare._approval_from_payload(data, production_pid=123, sha='b'*40, now=1100)
    env = prepare.make_environment(prod, root=root, database_url='postgresql://test:test@localhost/test_db',
                                   actors=actors, vk_confirmation='fixture-confirmation', health_port=18082)
    config = tmp_path/'candidate.env'; prepare.write_environment(config, env)
    path = root/'guard'/'owner-vk-replay-approval.json'
    monkeypatch.setattr(isolation, '_process_environment', lambda pid:prod)
    seen = []
    def read(path_seen, *, root, production_pid):
        seen.append((path_seen, root, production_pid)); return approval
    def scope(observed, acknowledged):
        assert observed == prod and acknowledged is approval; return actors
    monkeypatch.setattr(prepare, 'read_owner_vk_replay', read)
    monkeypatch.setattr(prepare,'read_designated_actor',scope)
    arguments = ['check_candidate_isolation','--production-pid','123','--candidate-env',str(config),
                 '--candidate-root',str(root),'--exclusive-reuse','--owner-vk-replay-approval',str(path)]
    monkeypatch.setattr(sys,'argv',arguments)
    assert isolation.main() == 0
    assert seen == [(path,root,123)]
    assert isolation._parse_candidate(config)['METRO_CANDIDATE_PROOF_ACTORS'] == '{"telegram":["11"],"vk":["12"],"max":["13"]}'
    assert '99' not in capsys.readouterr().out
    monkeypatch.setattr(sys,'argv',[v for v in arguments if v != '--exclusive-reuse'])
    assert isolation.main() == 2
