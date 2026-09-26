from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from scripts import prod_readiness_check
from scripts import production_acceptance
from scripts import runtime_observability_check


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self.status = status
        self._payload = payload
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def _request_headers(request: Any) -> dict[str, str]:
    return {str(k).casefold(): str(v) for k, v in request.header_items()}


def test_production_acceptance_uses_diagnostics_token_for_local_health(monkeypatch) -> None:
    monkeypatch.setenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", "diag-secret")

    def fake_urlopen(request, timeout=0):
        del timeout
        assert _request_headers(request)["x-metrotherapy-diagnostics-token"] == "diag-secret"
        return _FakeResponse(
            {
                "ok": True,
                "probe": "health",
                "db_engine": "postgres",
                "telegram_transport": "polling",
                "telegram_webhook_enabled": False,
            }
        )

    monkeypatch.setattr(production_acceptance.urllib.request, "urlopen", fake_urlopen)
    result = production_acceptance._http_json(
        "health",
        "http://127.0.0.1:8082/healthz",
        require_telegram_polling=True,
    )
    assert result.ok is True


def test_runtime_observability_uses_diagnostics_token(monkeypatch) -> None:
    monkeypatch.setenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", "diag-secret")

    def fake_urlopen(request, timeout=0):
        del timeout
        assert _request_headers(request)["x-metrotherapy-diagnostics-token"] == "diag-secret"
        return _FakeResponse(
            {
                "ok": True,
                "db_engine": "postgres",
                "telegram_transport": "polling",
                "telegram_webhook_enabled": False,
            }
        )

    monkeypatch.setattr(runtime_observability_check.urllib.request, "urlopen", fake_urlopen)
    result = runtime_observability_check._health_check()
    assert result.ok is True


def test_production_acceptance_scopes_probe_mutation_authorization(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, str] | None]] = []

    def fake_run(name, cmd, *, timeout=120, extra_env=None):
        del cmd, timeout
        calls.append((name, extra_env))
        return production_acceptance.AcceptanceResult(name=name, ok=True, detail="ok")

    def fake_http(name, url, **kwargs):
        del url, kwargs
        return production_acceptance.AcceptanceResult(name=name, ok=True, detail="ok")

    def fake_method(name, url, **kwargs):
        del url, kwargs
        return production_acceptance.AcceptanceResult(name=name, ok=True, detail="ok")

    monkeypatch.delenv(production_acceptance.PROBE_MUTATION_AUTH_ENV, raising=False)
    monkeypatch.setattr(production_acceptance, "_run", fake_run)
    monkeypatch.setattr(production_acceptance, "_http_json", fake_http)
    monkeypatch.setattr(production_acceptance, "_method_probe", fake_method)

    results = production_acceptance.collect_results(include_pytest=False)
    assert all(item.ok for item in results)
    scoped = {name: extra for name, extra in calls}
    assert scoped["user_scenario_gate:prod"] == {
        production_acceptance.PROBE_MUTATION_AUTH_ENV: "1"
    }
    assert scoped["prod_readiness"] is None
    assert scoped["runtime_observability"] is None
    assert production_acceptance.PROBE_MUTATION_AUTH_ENV not in os.environ


def test_prod_readiness_honors_external_writable_data_dir(monkeypatch, tmp_path: Path) -> None:
    release_root = tmp_path / "release"
    (release_root / "audio" / "demo").mkdir(parents=True)
    (release_root / "audio" / "full").mkdir(parents=True)
    writable_data = tmp_path / "state" / "data"
    writable_data.mkdir(parents=True)

    monkeypatch.setattr(prod_readiness_check, "ROOT", release_root)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AI_ENABLED", "0")
    monkeypatch.setenv("METRO_DB_ENGINE", "sqlite")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("TELEGRAM_TRANSPORT", "polling")
    monkeypatch.setenv("MESSENGER_WEBHOOK_ENABLED", "0")
    monkeypatch.setenv("PAYMENT_HTTP_ENABLED", "0")
    monkeypatch.setenv("PRIVACY_EXPORT_HTTP_ENABLED", "0")
    monkeypatch.setenv("MAX_WEBHOOK_ENABLED", "0")
    monkeypatch.setenv("VK_WEBHOOK_ENABLED", "0")
    monkeypatch.setenv("METRO_DATA_DIR", str(writable_data))
    monkeypatch.setenv("VALIDATOR_RELEASE_MODE", "0")
    monkeypatch.setenv("PROD_READINESS_RELEASE_MODE", "0")

    errors, _warnings = prod_readiness_check.run()
    assert not [error for error in errors if error.startswith("Required path missing:")]



def test_production_acceptance_accepts_public_redacted_ready_payload(monkeypatch) -> None:
    monkeypatch.delenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_TRANSPORT", "polling")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_ENABLED", "0")

    def fake_urlopen(request, timeout=0):
        del request, timeout
        return _FakeResponse({"ok": True, "service": "metrotherapy", "probe": "readiness"})

    monkeypatch.setattr(production_acceptance.urllib.request, "urlopen", fake_urlopen)
    result = production_acceptance._http_json(
        "ready",
        "http://127.0.0.1:8082/readyz",
        readiness=True,
        require_telegram_polling=True,
    )
    assert result.ok is True


def test_runtime_observability_accepts_public_redacted_health_payload(monkeypatch) -> None:
    monkeypatch.delenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", raising=False)

    def fake_urlopen(request, timeout=0):
        del request, timeout
        return _FakeResponse({"ok": True, "service": "metrotherapy", "probe": "health"})

    monkeypatch.setattr(runtime_observability_check.urllib.request, "urlopen", fake_urlopen)
    result = runtime_observability_check._health_check()
    assert result.ok is True


def test_runtime_observability_checks_actual_service_environment(monkeypatch) -> None:
    monkeypatch.setattr(runtime_observability_check, "_main_pid", lambda service: "123")
    monkeypatch.setattr(
        runtime_observability_check,
        "_process_environment",
        lambda pid: (
            {
                "METRO_DB_ENGINE": "postgres",
                "TELEGRAM_TRANSPORT": "polling",
                "TELEGRAM_WEBHOOK_ENABLED": "0",
            },
            None,
        ),
    )
    result = runtime_observability_check._runtime_contract_check()
    assert result.ok is True
    assert "db_engine=postgres" in result.detail


def test_runtime_observability_rejects_webhook_runtime_drift(monkeypatch) -> None:
    monkeypatch.setattr(runtime_observability_check, "_main_pid", lambda service: "123")
    monkeypatch.setattr(
        runtime_observability_check,
        "_process_environment",
        lambda pid: (
            {
                "METRO_DB_ENGINE": "postgres",
                "TELEGRAM_TRANSPORT": "webhook",
                "TELEGRAM_WEBHOOK_ENABLED": "1",
            },
            None,
        ),
    )
    result = runtime_observability_check._runtime_contract_check()
    assert result.ok is False
    assert "telegram_transport=webhook" in result.detail
    assert "telegram_webhook_enabled=true" in result.detail



def test_production_acceptance_treats_unreadable_env_file_as_unavailable(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / "metrotherapy.env"
    env_file.write_text("APP_ENV=prod\n", encoding="utf-8")

    original_read_text = Path.read_text

    def guarded_read_text(self: Path, *args, **kwargs):
        if self == env_file:
            raise PermissionError("denied")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    assert production_acceptance._load_env_file(str(env_file)) == {}
