from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_live_candidate_isolation import IsolationError, _parse_candidate, validate_isolation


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
