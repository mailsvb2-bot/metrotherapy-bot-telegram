from __future__ import annotations

import base64
import json
import logging
import os
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from services.probe_ledger import is_synthetic_user_id

log = logging.getLogger(__name__)

_GRANT_KINDS = {"tokens", "practices", "practice_package"}


class YooKassaProviderVerificationError(RuntimeError):
    """Raised when a YooKassa webhook cannot be verified as a provider fact."""


def _is_prod() -> bool:
    return (os.getenv("APP_ENV", "dev") or "dev").strip().lower() in {"prod", "production"}


def _truthy(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def provider_verification_required() -> bool:
    """Require provider source-of-truth verification unconditionally in production.

    Development and hermetic tests may opt in explicitly. Production must not have
    an environment-variable bypass because an unverified successful payload can
    otherwise reach the payment or refund access-mutation paths.
    """

    if _is_prod():
        return True
    raw = os.getenv("YOOKASSA_PROVIDER_VERIFICATION_REQUIRED")
    return _truthy(raw) if raw is not None else False


def _credential_pair(source: str = "primary") -> tuple[str, str]:
    if source == "test":
        shop_id = (os.getenv("YOOKASSA_TEST_SHOP_ID") or "").strip()
        api_key = (os.getenv("YOOKASSA_TEST_SECRET_KEY") or "").strip()
        if bool(shop_id) != bool(api_key):
            raise YooKassaProviderVerificationError("incomplete_yookassa_test_credentials")
        if not shop_id:
            raise YooKassaProviderVerificationError("missing_yookassa_test_credentials")
        return shop_id, api_key
    shop_id = (os.getenv("YOOKASSA_SHOP_ID") or "").strip()
    api_key = (os.getenv("YOOKASSA_SECRET_KEY") or "").strip()
    if not shop_id or not api_key:
        raise YooKassaProviderVerificationError("missing_yookassa_credentials")
    return shop_id, api_key


def _test_credentials_available() -> bool:
    shop_id = (os.getenv("YOOKASSA_TEST_SHOP_ID") or "").strip()
    api_key = (os.getenv("YOOKASSA_TEST_SECRET_KEY") or "").strip()
    return bool(shop_id and api_key)


def _auth_header(source: str = "primary") -> str:
    shop_id, api_key = _credential_pair(source)
    encoded = base64.b64encode(f"{shop_id}:{api_key}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def _fetch_provider_object(
    path: str,
    *,
    object_kind: str,
    credential_source: str = "primary",
) -> dict[str, Any]:
    req = urllib.request.Request(
        f"https://api.yookassa.ru/v3/{path.lstrip('/')}",
        method="GET",
        headers={"Authorization": _auth_header(credential_source), "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        log.error(
            "YooKassa %s verification failed: status=%s body=%s",
            object_kind,
            exc.code,
            "<redacted>" if _is_prod() else body[:1000],
        )
        raise YooKassaProviderVerificationError(f"provider_http_{exc.code}") from exc
    except OSError as exc:
        raise YooKassaProviderVerificationError(f"provider_network:{type(exc).__name__}") from exc
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise YooKassaProviderVerificationError("provider_bad_json") from exc
    if not isinstance(payload, dict):
        raise YooKassaProviderVerificationError("provider_bad_payload")
    return payload


def _fallback_allowed(exc: YooKassaProviderVerificationError) -> bool:
    return str(exc) in {"provider_http_403", "provider_http_404"}


def _provider_metadata_user_id(provider: dict[str, Any]) -> int:
    metadata = _metadata(provider)
    for key in ("external_user_id", "user_id", "telegram_user_id"):
        raw = str(metadata.get(key) or "").strip()
        if not raw:
            continue
        try:
            value = int(raw, 10)
        except ValueError:
            continue
        if str(value) == raw and value != 0:
            return value
    return 0


def _assert_safe_test_payment(provider: dict[str, Any]) -> None:
    if provider.get("test") is not True:
        raise YooKassaProviderVerificationError("test_credentials_returned_non_test_payment")
    if str(_metadata(provider).get("project") or "").strip() != "metrotherapy":
        raise YooKassaProviderVerificationError("test_payment_project_mismatch")
    user_id = _provider_metadata_user_id(provider)
    if not is_synthetic_user_id(user_id):
        raise YooKassaProviderVerificationError("test_payment_user_not_synthetic")


def _fetch_payment_with_test_fallback(payment_id: str) -> dict[str, Any]:
    path = f"payments/{payment_id}"
    try:
        return _fetch_provider_object(path, object_kind="payment")
    except YooKassaProviderVerificationError as exc:
        if not _test_credentials_available() or not _fallback_allowed(exc):
            raise
    provider = _fetch_provider_object(
        path,
        object_kind="payment",
        credential_source="test",
    )
    _assert_safe_test_payment(provider)
    return provider


def _fetch_refund_with_test_fallback(refund_id: str) -> dict[str, Any]:
    path = f"refunds/{refund_id}"
    try:
        return _fetch_provider_object(path, object_kind="refund")
    except YooKassaProviderVerificationError as exc:
        if not _test_credentials_available() or not _fallback_allowed(exc):
            raise
    refund = _fetch_provider_object(
        path,
        object_kind="refund",
        credential_source="test",
    )
    payment_id = str(refund.get("payment_id") or "").strip()
    if not payment_id:
        raise YooKassaProviderVerificationError("test_refund_payment_id_missing")
    payment = _fetch_provider_object(
        f"payments/{payment_id}",
        object_kind="payment",
        credential_source="test",
    )
    _assert_safe_test_payment(payment)
    return refund


def fetch_yookassa_payment(payment_id: str) -> dict[str, Any]:
    payment_id = (payment_id or "").strip()
    if not payment_id:
        raise YooKassaProviderVerificationError("missing_provider_payment_id")
    return _fetch_payment_with_test_fallback(payment_id)


def fetch_yookassa_refund(refund_id: str) -> dict[str, Any]:
    refund_id = (refund_id or "").strip()
    if not refund_id:
        raise YooKassaProviderVerificationError("missing_provider_refund_id")
    return _fetch_refund_with_test_fallback(refund_id)


def _minor(amount: dict[str, Any] | None) -> int:
    if not isinstance(amount, dict):
        return 0
    raw = str(amount.get("value") or "0").replace(",", ".").strip()
    try:
        value = Decimal(raw).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return 0
    return int(value * 100)


def _object(payload: dict[str, Any]) -> dict[str, Any]:
    obj = payload.get("object")
    return obj if isinstance(obj, dict) else {}


def _amount(payload: dict[str, Any]) -> dict[str, Any]:
    amount = payload.get("amount")
    return amount if isinstance(amount, dict) else {}


def _metadata(payload: dict[str, Any]) -> dict[str, Any]:
    meta = payload.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _grant_candidate(payload: dict[str, Any]) -> bool:
    obj = _object(payload)
    status = str(obj.get("status") or payload.get("status") or "").strip().lower()
    event = str(payload.get("event") or "").strip().lower()
    meta = _metadata(obj)
    kind = str(meta.get("kind") or "").strip().lower()
    package_id = str(meta.get("package_id") or "").strip()
    return (event == "payment.succeeded" or status == "succeeded") and (kind in _GRANT_KINDS or bool(package_id))


def webhook_requires_provider_verification(payload: dict[str, Any]) -> bool:
    """Every persisted provider webhook must be authenticated in production."""

    obj = _object(payload)
    return bool(str(obj.get("id") or payload.get("id") or "").strip())


def verify_yookassa_webhook_with_provider(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Verify a payment webhook and return the canonical provider payment object."""

    if not provider_verification_required():
        return None
    if not webhook_requires_provider_verification(payload):
        raise YooKassaProviderVerificationError("missing_provider_payment_id")

    obj = _object(payload)
    payment_id = str(obj.get("id") or payload.get("id") or "").strip()
    provider = fetch_yookassa_payment(payment_id)

    if str(provider.get("id") or "").strip() != payment_id:
        raise YooKassaProviderVerificationError("provider_id_mismatch")
    if _grant_candidate(payload) and str(provider.get("status") or "").strip().lower() != "succeeded":
        raise YooKassaProviderVerificationError("provider_status_not_succeeded")

    webhook_amount = _amount(obj)
    provider_amount = _amount(provider)
    if _minor(webhook_amount) != _minor(provider_amount):
        raise YooKassaProviderVerificationError("provider_amount_mismatch")
    if str(webhook_amount.get("currency") or "RUB").upper() != str(provider_amount.get("currency") or "RUB").upper():
        raise YooKassaProviderVerificationError("provider_currency_mismatch")

    webhook_meta = _metadata(obj)
    provider_meta = _metadata(provider)
    for key in ("external_user_id", "user_id", "kind", "package_id", "gift_token"):
        left = str(webhook_meta.get(key) or "").strip()
        right = str(provider_meta.get(key) or "").strip()
        if left != right:
            raise YooKassaProviderVerificationError(f"provider_metadata_{key}_mismatch")
    return provider


def verify_yookassa_refund_webhook_with_provider(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Verify ``refund.succeeded`` through ``GET /v3/refunds/{refund_id}``.

    The webhook body is caller-controlled input. Access revocation is allowed only
    from the canonical refund object returned by YooKassa and only when refund id,
    payment id, status, amount and currency all agree.
    """

    if not provider_verification_required():
        return None

    event = str(payload.get("event") or "").strip().lower()
    obj = _object(payload)
    refund_id = str(obj.get("id") or payload.get("id") or "").strip()
    payment_id = str(obj.get("payment_id") or "").strip()
    if event != "refund.succeeded":
        raise YooKassaProviderVerificationError("unexpected_refund_event")
    if not refund_id:
        raise YooKassaProviderVerificationError("missing_provider_refund_id")
    if not payment_id:
        raise YooKassaProviderVerificationError("missing_refund_payment_id")

    provider = fetch_yookassa_refund(refund_id)
    if str(provider.get("id") or "").strip() != refund_id:
        raise YooKassaProviderVerificationError("provider_refund_id_mismatch")
    if str(provider.get("payment_id") or "").strip() != payment_id:
        raise YooKassaProviderVerificationError("provider_refund_payment_id_mismatch")
    if str(provider.get("status") or "").strip().lower() != "succeeded":
        raise YooKassaProviderVerificationError("provider_refund_not_succeeded")

    webhook_amount = _amount(obj)
    provider_amount = _amount(provider)
    if _minor(webhook_amount) <= 0 or _minor(webhook_amount) != _minor(provider_amount):
        raise YooKassaProviderVerificationError("provider_refund_amount_mismatch")
    if str(webhook_amount.get("currency") or "RUB").upper() != str(provider_amount.get("currency") or "RUB").upper():
        raise YooKassaProviderVerificationError("provider_refund_currency_mismatch")
    return provider
