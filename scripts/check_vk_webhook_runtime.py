"""Verify the VK confirmation contract against the running local ingress.

Run from the repository root with the same environment and Python as the
service: python -m scripts.check_vk_webhook_runtime. No provider or proxy
request is made, and only the confirmation event (no user data) is sent.
"""

from __future__ import annotations

import hmac
import json
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address
from urllib.parse import urlsplit

from config.settings import settings
from runtime.ingress_flags import http_ingress_enabled, vk_webhook_enabled
from runtime.messenger_webhooks import VK_WEBHOOK_PATH, _resolve_ingress_bind
from runtime.telegram_transport import telegram_transport


def _loopback_host(bind_host: str) -> str | None:
    if bind_host.lower() == "localhost":
        return "127.0.0.1"
    try:
        addr = ip_address(bind_host)
    except ValueError:
        return None
    if addr.is_unspecified:
        return "127.0.0.1" if addr.version == 4 else "::1"
    return str(addr) if addr.is_loopback else None


def _probe(host: str, port: int, *, group_id: int, secret: str, expected: str) -> str:
    connection = HTTPConnection(host, port, timeout=3)
    expected_bytes = expected.encode("utf-8")
    try:
        connection.request(
            "POST",
            VK_WEBHOOK_PATH,
            body=json.dumps({"type": "confirmation", "group_id": group_id, "secret": secret}),
            headers={"Content-Type": "application/json"},
        )
        with connection.getresponse() as response:
            if response.status != 200:
                return f"HTTP_{response.status}"
            if response.headers.get_content_type() != "text/plain":
                return "NOT_PLAIN_TEXT"
            body = response.read(len(expected_bytes) + 1)
            return "OK" if hmac.compare_digest(body, expected_bytes) else "CONFIRMATION_MISMATCH"
    except (OSError, HTTPException):
        return "LOCAL_CONNECTION_FAILED"
    finally:
        connection.close()


def run() -> tuple[str, int]:
    if not vk_webhook_enabled():
        return "VK_ROUTE_DISABLED", 2
    try:
        group_id = int(settings.VK_GROUP_ID)
    except (TypeError, ValueError):
        return "VK_GROUP_ID_INVALID", 2
    if group_id <= 0:
        return "VK_GROUP_ID_INVALID", 2
    secret = settings.VK_SECRET.strip()
    expected = settings.VK_CONFIRMATION_TOKEN.strip()
    if not settings.VK_GROUP_TOKEN.strip() or not secret or not expected:
        return "VK_ENV_INCOMPLETE", 2

    try:
        base_url = urlsplit(settings.MESSENGER_PUBLIC_BASE_URL)
    except ValueError:
        return "PUBLIC_BASE_INVALID", 2
    if base_url.scheme != "https" or not base_url.hostname or base_url.username is not None:
        return "PUBLIC_BASE_INVALID", 2

    try:
        bind_host, port = _resolve_ingress_bind(
            ingress_enabled=http_ingress_enabled(),
            telegram_enabled=telegram_transport() == "webhook",
        )
    except RuntimeError:
        return "INGRESS_BIND_CONFLICT", 2
    host = _loopback_host(bind_host)
    if host is None:
        return "INGRESS_BIND_NOT_LOOPBACK", 2
    result = _probe(host, port, group_id=group_id, secret=secret, expected=expected)
    return result, 0 if result == "OK" else 1


def main() -> int:
    result, code = run()
    print(f"VK_LOCAL_CONFIRMATION result={result}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
