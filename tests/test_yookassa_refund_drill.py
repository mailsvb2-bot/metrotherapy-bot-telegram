from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from services.probe_ledger import is_synthetic_user_id


ROOT = Path(__file__).resolve().parents[1]
DRILL = ROOT / "scripts" / "yookassa_refund_drill.py"
WORKER = ROOT / "scripts" / "run_deploy_worker_observed.sh"


_DRILL_ENV_KEYS = (
    "APP_ENV",
    "YOOKASSA_SHOP_ID",
    "YOOKASSA_SECRET_KEY",
    "YOOKASSA_TEST_SHOP_ID",
    "YOOKASSA_TEST_SECRET_KEY",
    "YOOKASSA_RECEIPT_EMAIL",
    "PAYMENT_RECEIPT_EMAIL",
    "ADMIN_EMAIL",
    "YOOKASSA_TAX_SYSTEM_CODE",
    "YOOKASSA_VAT_CODE",
    "YOOKASSA_PAYMENT_SUBJECT",
    "YOOKASSA_PAYMENT_MODE",
    "YOOKASSA_PROVIDER_VERIFICATION_REQUIRED",
    "DATABASE_URL",
    "METRO_DB_ENGINE",
    "LOAD_DOTENV",
    "YOOKASSA_DRILL_CREDENTIAL_SOURCE",
)
_ABSENT = object()


@pytest.fixture(autouse=True)
def _restore_drill_environment():
    snapshot = {name: os.environ.get(name, _ABSENT) for name in _DRILL_ENV_KEYS}
    try:
        yield
    finally:
        for name, value in snapshot.items():
            if value is _ABSENT:
                os.environ.pop(name, None)
            else:
                os.environ[name] = str(value)


def _load_drill():
    spec = importlib.util.spec_from_file_location("yookassa_refund_drill_contract", DRILL)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_user_ids_are_deterministic_distinct_and_reserved() -> None:
    module = _load_drill()
    first = module._probe_user_ids_for_trigger("1" * 40)
    repeated = module._probe_user_ids_for_trigger("1" * 40)
    other = module._probe_user_ids_for_trigger("2" * 40)

    assert first == repeated
    assert first != other
    assert len(set(first)) == 3
    assert all(is_synthetic_user_id(user_id) for user_id in first)


def test_probe_user_ids_fallback_only_without_valid_trigger() -> None:
    module = _load_drill()

    assert module._probe_user_ids_for_trigger("") == (-913_800_001, -913_800_002, -913_800_003)
    assert module._probe_user_ids_for_trigger("not-a-sha") == (-913_800_001, -913_800_002, -913_800_003)


def test_non_test_shop_is_rejected_before_waiting_or_refunding(monkeypatch) -> None:
    module = _load_drill()
    waited = False

    monkeypatch.setattr(module, "_payment_payload", lambda **_kwargs: {})
    monkeypatch.setattr(
        module,
        "_provider_request",
        lambda *_args, **_kwargs: {"id": "provider-payment", "test": False},
    )

    def fail_wait(_payment_id: str):
        nonlocal waited
        waited = True
        raise AssertionError("non-test payment must stop before provider polling")

    monkeypatch.setattr(module, "_wait_provider_payment", fail_wait)

    with pytest.raises(module.RefundDrillError, match="test_shop_required"):
        module._create_test_payment(user_id=-9138001, package_id="practice_start_7")
    assert waited is False


def test_missing_test_flag_is_rejected_fail_closed(monkeypatch) -> None:
    module = _load_drill()
    monkeypatch.setattr(module, "_payment_payload", lambda **_kwargs: {})
    monkeypatch.setattr(
        module,
        "_provider_request",
        lambda *_args, **_kwargs: {"id": "provider-payment"},
    )

    with pytest.raises(module.RefundDrillError, match="test_shop_required"):
        module._create_test_payment(user_id=-9138002, package_id="practice_start_7")


def test_test_shop_payment_advances_to_provider_poll(monkeypatch) -> None:
    module = _load_drill()
    expected = {"id": "provider-payment", "test": True, "status": "succeeded"}
    monkeypatch.setattr(module, "_payment_payload", lambda **_kwargs: {})
    monkeypatch.setattr(module, "_provider_request", lambda *_args, **_kwargs: dict(expected))
    monkeypatch.setattr(module, "_wait_provider_payment", lambda payment_id: {**expected, "id": payment_id})

    result = module._create_test_payment(user_id=-9138003, package_id="practice_start_7")

    assert result["test"] is True
    assert result["id"] == "provider-payment"


def test_provider_payment_must_remain_test_after_get(monkeypatch) -> None:
    module = _load_drill()
    monkeypatch.setattr(
        module,
        "_provider_request",
        lambda path, **_kwargs: {
            "id": path.rsplit("/", 1)[-1],
            "test": False,
            "status": "succeeded",
            "paid": True,
            "refundable": True,
        },
    )

    with pytest.raises(module.RefundDrillError, match="provider_payment_not_test"):
        module._wait_provider_payment("provider-payment")


def test_provider_payment_get_is_leaf_safe_and_uses_drill_credentials(monkeypatch) -> None:
    module = _load_drill()
    calls = []

    def provider_request(path: str, *, method: str, **_kwargs):
        calls.append((path, method))
        return {
            "id": "provider-payment",
            "test": True,
            "status": "succeeded",
            "paid": True,
            "refundable": True,
        }

    monkeypatch.setattr(module, "_provider_request", provider_request)

    result = module._wait_provider_payment("provider-payment")

    assert result["id"] == "provider-payment"
    assert calls == [("payments/provider-payment", "GET")]


def test_provider_refund_get_is_leaf_safe(monkeypatch) -> None:
    module = _load_drill()
    calls = []

    def provider_request(path: str, *, method: str, **_kwargs):
        calls.append((path, method))
        return {
            "id": "refund-id",
            "payment_id": "provider-payment",
            "status": "succeeded",
        }

    monkeypatch.setattr(module, "_provider_request", provider_request)

    result = module._wait_provider_refund("refund-id", "provider-payment")

    assert result["id"] == "refund-id"
    assert calls == [("refunds/refund-id", "GET")]


def test_redacted_provider_ids_never_publish_raw_identifier() -> None:
    module = _load_drill()
    raw = "2f1d4bd0-000f-5000-9000-secret-provider-id"

    redacted = module._redacted_id(raw)

    assert raw not in redacted
    assert redacted.startswith("sha256:")
    assert len(redacted) < len(raw) + 20


def test_documented_test_card_is_assembled_not_stored_as_contiguous_pan() -> None:
    source = DRILL.read_text(encoding="utf-8")
    module = _load_drill()

    assert "5555555555554444" not in source
    assert module._TEST_CARD_NUMBER == "5555555555554444"
    assert is_synthetic_user_id(module._FULL_USER_ID) is True
    assert is_synthetic_user_id(module._PARTIAL_USER_ID) is True
    assert is_synthetic_user_id(module._RESERVED_USER_ID) is True


def test_full_refund_assert_accepts_zero_available_balances(monkeypatch) -> None:
    module = _load_drill()
    monkeypatch.setattr(module, "_wait_refund_state", lambda _refund_id, _status: {"tokens_affected": 60, "debt_tokens": 0})
    monkeypatch.setattr(
        module,
        "_lot_state",
        lambda _payment_id: {
            "available_tokens": 0,
            "refunded_tokens": 60,
        },
    )
    monkeypatch.setattr(
        module,
        "_wallet_state",
        lambda _user_id: {
            "available_tokens": 0,
            "refunded_tokens": 60,
        },
    )
    monkeypatch.setattr(
        module,
        "_payment_state",
        lambda _payment_id: {"processing_status": "refunded"},
    )
    def count(sql: str, _params=()):
        if "status!='revoked'" in sql or "status!='cancelled'" in sql:
            return 0
        return 1

    monkeypatch.setattr(module, "_count", count)
    monkeypatch.setattr(module, "_post_replay", lambda _refund: {"ok": True, "inserted": False})

    result = module._assert_full_refund(
        {"id": "payment-id"},
        {"id": "refund-id"},
        wallet_before_refund={"available_tokens": 60, "refunded_tokens": 0},
    )

    assert result.startswith("full=ok")


def test_full_refund_assert_uses_wallet_delta_not_absolute_zero(monkeypatch) -> None:
    module = _load_drill()
    monkeypatch.setattr(module, "_wait_refund_state", lambda _refund_id, _status: {"tokens_affected": 60, "debt_tokens": 0})
    monkeypatch.setattr(
        module,
        "_lot_state",
        lambda _payment_id: {
            "available_tokens": 0,
            "refunded_tokens": 60,
        },
    )
    monkeypatch.setattr(
        module,
        "_wallet_state",
        lambda _user_id: {
            "available_tokens": 17,
            "refunded_tokens": 120,
        },
    )
    monkeypatch.setattr(module, "_payment_state", lambda _payment_id: {"processing_status": "refunded"})

    def count(sql: str, _params=()):
        if "status!='revoked'" in sql or "status!='cancelled'" in sql:
            return 0
        return 1

    monkeypatch.setattr(module, "_count", count)
    monkeypatch.setattr(module, "_post_replay", lambda _refund: {"ok": True, "inserted": False})

    result = module._assert_full_refund(
        {"id": "payment-id"},
        {"id": "refund-id"},
        wallet_before_refund={"available_tokens": 77, "refunded_tokens": 60},
    )

    assert result.startswith("full=ok")


def test_drill_result_requires_all_three_provider_backed_scenarios(monkeypatch) -> None:
    module = _load_drill()
    module.TRIGGER_SHA = "a" * 40
    monkeypatch.setattr(module, "_require_trigger", lambda: None)
    monkeypatch.setattr(module, "_prepare_environment", lambda: None)
    monkeypatch.setattr(module, "_run_full_scenario", lambda: "full=ok")
    monkeypatch.setattr(module, "_run_partial_scenario", lambda: "partial=ok")
    monkeypatch.setattr(module, "_run_reserved_scenario", lambda: "reserved=ok")

    result = module.run_drill()

    assert "status=ok" in result
    assert "provider_test=true" in result
    assert "provider_get_refund=ok" in result
    assert "webhook_refund_succeeded=observed" in result
    assert "full=ok" in result
    assert "partial=ok" in result
    assert "reserved=ok" in result


def test_worker_runs_refund_drill_only_after_inner_deploy_success() -> None:
    source = WORKER.read_text(encoding="utf-8")

    inner = source.index('/usr/bin/bash "$INNER_WORKER"')
    inner_success_guard = source.index('if [ "$INNER_CODE" -ne 0 ]')
    marker = source.index('[yookassa-refund-live-proof-request]')
    invocation = source.index(
        'run_post_deploy_audit "yookassa_refund" "$YOOKASSA_REFUND_DRILL" 42'
    )
    completion = source.index("deploy worker completed trigger=%s")

    assert inner < inner_success_guard < marker < invocation < completion
    assert 'YOOKASSA_REFUND_DRILL="${YOOKASSA_REFUND_DRILL:-$APP_DIR/scripts/yookassa_refund_drill_guard.py}"' in source
    assert 'python_bin="$YOOKASSA_REFUND_PYTHON"' in source
    assert '"$python_bin" "$runner"' in source
    assert '[ops-live-proof-result]' in source


def test_drill_source_exercises_public_webhook_and_provider_refund_get() -> None:
    source = DRILL.read_text(encoding="utf-8")

    assert "/pay/yookassa/webhook" in source
    assert '_provider_request(f"refunds/{refund_id}", method="GET")' in source
    assert '"refund.succeeded"' in source
    assert "refund_partial_recorded" in source
    assert "refund_action_required" in source
    assert "pending_premium_not_revoked" in source


def _env_selection(**overrides: str) -> dict[str, str]:
    base = {
        "APP_ENV": "production",
        "YOOKASSA_SHOP_ID": "prod-shop",
        "YOOKASSA_SECRET_KEY": "prod-secret",
        "YOOKASSA_TEST_SHOP_ID": "",
        "YOOKASSA_TEST_SECRET_KEY": "",
        "YOOKASSA_PROVIDER_VERIFICATION_REQUIRED": "1",
        "YOOKASSA_RECEIPT_EMAIL": "",
        "PAYMENT_RECEIPT_EMAIL": "",
        "ADMIN_EMAIL": "",
        "YOOKASSA_TAX_SYSTEM_CODE": "",
        "YOOKASSA_VAT_CODE": "",
        "YOOKASSA_PAYMENT_SUBJECT": "",
        "YOOKASSA_PAYMENT_MODE": "",
        "DATABASE_URL": "postgresql://example.invalid/db",
        "METRO_DB_ENGINE": "postgres",
    }
    base.update(overrides)
    return base


def test_refund_drill_prefers_dedicated_test_shop_credentials(monkeypatch) -> None:
    module = _load_drill()
    monkeypatch.setattr(
        module,
        "_load_env",
        lambda _names: _env_selection(
            YOOKASSA_TEST_SHOP_ID="test-shop",
            YOOKASSA_TEST_SECRET_KEY="test-secret",
        ),
    )

    module._prepare_environment()

    assert module.os.environ["YOOKASSA_SHOP_ID"] == "test-shop"
    assert module.os.environ["YOOKASSA_SECRET_KEY"] == "test-secret"
    assert module.os.environ["YOOKASSA_DRILL_CREDENTIAL_SOURCE"] == "test"


def test_refund_drill_falls_back_to_primary_credentials_when_test_pair_absent(
    monkeypatch,
) -> None:
    module = _load_drill()
    monkeypatch.setattr(module, "_load_env", lambda _names: _env_selection())

    module._prepare_environment()

    assert module.os.environ["YOOKASSA_SHOP_ID"] == "prod-shop"
    assert module.os.environ["YOOKASSA_SECRET_KEY"] == "prod-secret"
    assert module.os.environ["YOOKASSA_DRILL_CREDENTIAL_SOURCE"] == "production"


@pytest.mark.parametrize(
    ("shop_id", "secret_key"),
    [("test-shop", ""), ("", "test-secret")],
)
def test_refund_drill_rejects_incomplete_test_shop_pair(
    monkeypatch,
    shop_id: str,
    secret_key: str,
) -> None:
    module = _load_drill()
    monkeypatch.setattr(
        module,
        "_load_env",
        lambda _names: _env_selection(
            YOOKASSA_TEST_SHOP_ID=shop_id,
            YOOKASSA_TEST_SECRET_KEY=secret_key,
        ),
    )

    with pytest.raises(
        module.RefundDrillError,
        match="yookassa_test_credentials_incomplete",
    ):
        module._prepare_environment()
