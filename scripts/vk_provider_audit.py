from __future__ import annotations

"""Sanitized production audit for the VK community bot and Callback API.

The script intentionally prints only non-secret status fields. It validates the
community token, callback server ownership/status, secret and confirmation-code
matches, API version, and the two events required by Metrotherapy.
"""

import hmac
import json
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


API_BASE = "https://api.vk.com/method"
DEFAULT_API_VERSION = "5.199"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _secret_equal(left: str, right: str) -> bool:
    # Compare bytes so unexpected non-ASCII provider values fail normally.
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _safe_error(payload: dict[str, Any], fallback: str = "VK_API_ERROR") -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        raw_code = error.get("error_code")
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            code = 0
        return f"VK_ERROR_{code}" if code else fallback
    raw = payload.get("error")
    # Only emit fixed local diagnostics; external strings can contain secrets.
    return raw if isinstance(raw, str) and raw in {
        "TLS_VERIFY_ERROR", "DNS_ERROR", "NETWORK_TIMEOUT", "CONNECTION_REFUSED",
        "NETWORK_OR_TLS_ERROR", "INVALID_JSON", "INVALID_RESPONSE",
    } else fallback


def _api_call(token: str, api_version: str, method: str, params: dict[str, Any]) -> tuple[dict[str, Any], int]:
    body = urllib.parse.urlencode(
        {
            **params,
            "access_token": token,
            "v": api_version,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{API_BASE}/{method}",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
            http_status = int(response.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        http_status = int(exc.code)
    except ssl.SSLCertVerificationError:
        return {"error": "TLS_VERIFY_ERROR"}, 0
    except socket.gaierror:
        return {"error": "DNS_ERROR"}, 0
    except (TimeoutError, socket.timeout):
        return {"error": "NETWORK_TIMEOUT"}, 0
    except ConnectionRefusedError:
        return {"error": "CONNECTION_REFUSED"}, 0
    except (urllib.error.URLError, OSError, ssl.SSLError):
        return {"error": "NETWORK_OR_TLS_ERROR"}, 0

    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {"error": "INVALID_JSON"}, http_status
    if not isinstance(payload, dict):
        return {"error": "INVALID_RESPONSE"}, http_status
    if isinstance(payload.get("error"), dict):
        try:
            vk_code = int(payload["error"].get("error_code") or 0)
        except (TypeError, ValueError):
            vk_code = 0
        return payload, vk_code or http_status
    return payload, http_status


def _error(stage: str, *, group_id: str, code: int, payload: dict[str, Any], details: str = "") -> tuple[str, int]:
    suffix = f" {details}" if details else ""
    return (
        f"status=error stage={stage} group={group_id or 'unknown'} code={int(code)} "
        f"error={_safe_error(payload)}{suffix}"
    ), 1


def _response_object(payload: dict[str, Any]) -> dict[str, Any]:
    response = payload.get("response")
    return response if isinstance(response, dict) else {}


def _group_ids(payload: dict[str, Any]) -> list[int]:
    response = payload.get("response")
    items: Any
    if isinstance(response, list):
        items = response
    elif isinstance(response, dict):
        items = response.get("groups") or response.get("items") or []
    else:
        items = []
    result: list[int] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                result.append(int(item.get("id")))
            except (TypeError, ValueError):
                continue
    return result


def _servers(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items = _response_object(payload).get("items") or []
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def run() -> tuple[str, int]:
    token = _env("VK_GROUP_TOKEN")
    group_id_raw = _env("VK_GROUP_ID")
    secret = _env("VK_SECRET")
    confirmation = _env("VK_CONFIRMATION_TOKEN")
    public_base = _env("MESSENGER_PUBLIC_BASE_URL").rstrip("/")
    api_version = _env("VK_API_VERSION") or DEFAULT_API_VERSION

    missing = [
        name
        for name, value in (
            ("VK_GROUP_TOKEN", token),
            ("VK_GROUP_ID", group_id_raw),
            ("VK_SECRET", secret),
            ("VK_CONFIRMATION_TOKEN", confirmation),
            ("MESSENGER_PUBLIC_BASE_URL", public_base),
        )
        if not value
    ]
    if missing:
        return (
            "status=error stage=config group=unknown code=0 error=MISSING_" + "_".join(missing)
        ), 2
    try:
        group_id = int(group_id_raw)
    except ValueError:
        return "status=error stage=config group=unknown code=0 error=VK_GROUP_ID_INVALID", 3
    if group_id <= 0:
        return "status=error stage=config group=unknown code=0 error=VK_GROUP_ID_INVALID", 3
    try:
        base_url = urllib.parse.urlsplit(public_base)
        valid_base = (base_url.scheme == "https" and bool(base_url.hostname) and not base_url.username
                      and not base_url.password and not base_url.query and not base_url.fragment)
    except ValueError:
        valid_base = False
    if not valid_base or not re.fullmatch(r"[0-9]{1,2}[.][0-9]{1,3}", api_version):
        return f"status=error stage=config group={group_id} code=0 error=PUBLIC_BASE_OR_API_INVALID", 4

    group_payload, code = _api_call(
        token,
        api_version,
        "groups.getById",
        {"group_id": group_id},
    )
    if code != 200 or group_id not in _group_ids(group_payload):
        return _error("group", group_id=str(group_id), code=code, payload=group_payload)

    confirmation_payload, code = _api_call(
        token,
        api_version,
        "groups.getCallbackConfirmationCode",
        {"group_id": group_id},
    )
    confirmation_code = str(_response_object(confirmation_payload).get("code") or "").strip()
    if code != 200:
        return _error("confirmation", group_id=str(group_id), code=code, payload=confirmation_payload)
    confirmation_ok = bool(confirmation_code and _secret_equal(confirmation_code, confirmation))
    # Continue read-only inspection after a mismatch. A stale local code can
    # coexist with a disabled/incorrectly registered callback server; fixing
    # only the first symptom would not restore a customer message journey.
    servers_payload, code = _api_call(
        token, api_version, "groups.getCallbackServers", {"group_id": group_id},
    )
    if code != 200:
        return _error("servers", group_id=str(group_id), code=code, payload=servers_payload,
                      details=f"confirmation={'match' if confirmation_ok else 'mismatch'}")

    expected_url = f"{public_base}/webhooks/vk"
    servers = _servers(servers_payload)
    matching = [server for server in servers if str(server.get("url") or "").strip().rstrip("/") == expected_url]
    # A different hostname with the same callback path and secret identifies
    # a plausible old server. Report only an unambiguous numeric ID and safe
    # status; never emit the provider-supplied URL, title or credentials.
    def old_candidate(server: dict[str, Any]) -> bool:
        try:
            value = urllib.parse.urlsplit(str(server.get("url") or ""))
        except ValueError:
            return False
        return (value.scheme == "https" and bool(value.hostname) and not value.username and not value.password
                and not value.query and not value.fragment and value.path.rstrip("/") == "/webhooks/vk"
                and _secret_equal(str(server.get("secret_key") or "").strip(), secret))

    alternative = [server for server in servers if old_candidate(server)] if not matching else []
    details = f"api={api_version} webhook={'present' if matching else 'missing'} confirmation={'match' if confirmation_ok else 'mismatch'}"
    selected = matching if matching else alternative
    if len(selected) != 1:
        error = "MULTIPLE_MATCHING_SERVERS" if len(matching) > 1 else (
            "AMBIGUOUS_OLD_SERVERS" if len(alternative) > 1 else "WEBHOOK_NOT_REGISTERED")
        return f"status=error stage=servers group={group_id} code=200 error={error} {details}", 7
    server = selected[0]
    raw_status = str(server.get("status") or "").strip().lower()
    server_status = raw_status if raw_status in {"ok", "failed", "unconfigured", "wait", "unconfirmed"} else "unknown"
    server_secret = str(server.get("secret_key") or "").strip()
    secret_ok = bool(server_secret and _secret_equal(server_secret, secret))
    try:
        server_id = int(server.get("id"))
    except (TypeError, ValueError):
        server_id = 0
    details += f" server={server_status} secret={'match' if secret_ok else 'mismatch'}"
    if server_id <= 0:
        return f"status=error stage=servers group={group_id} code=200 error=SERVER_ID_INVALID {details}", 10
    details += f" server_id={server_id}"
    settings_payload, code = _api_call(
        token, api_version, "groups.getCallbackSettings", {"group_id": group_id, "server_id": server_id},
    )
    if code != 200:
        return _error("callback_settings", group_id=str(group_id), code=code, payload=settings_payload, details=details)
    callback_settings = _response_object(settings_payload)
    raw_version = str(callback_settings.get("api_version") or "").strip()
    callback_api_version = raw_version if re.fullmatch(r"[0-9]{1,2}[.][0-9]{1,3}", raw_version) else "unknown"
    events = callback_settings.get("events") if isinstance(callback_settings.get("events"), dict) else {}
    message_new = _enabled(events.get("message_new"))
    message_event = _enabled(events.get("message_event"))
    details += f" callback_api={callback_api_version} message_new={int(message_new)} message_event={int(message_event)}"
    # Report every verified field in one result, but never mark the release
    # healthy unless all requirements match the exact configured endpoint.
    if not matching:
        return f"status=error stage=servers group={group_id} code=200 error=WEBHOOK_NOT_REGISTERED {details}", 7
    if not confirmation_ok:
        return f"status=error stage=confirmation group={group_id} code=200 error=CONFIRMATION_MISMATCH {details}", 6
    if server_status != "ok":
        return f"status=error stage=servers group={group_id} code=200 error=SERVER_{server_status.upper()} {details}", 8
    if not secret_ok:
        return f"status=error stage=servers group={group_id} code=200 error=SECRET_MISMATCH {details}", 9
    if callback_api_version != api_version:
        return f"status=error stage=callback_settings group={group_id} code=200 error=API_VERSION_MISMATCH {details}", 11
    if not message_new or not message_event:
        return f"status=error stage=callback_settings group={group_id} code=200 error=EVENTS_DISABLED {details}", 12

    return (
        f"status=ok stage=callback_settings group={group_id} code=200 error=NONE "
        f"api={callback_api_version or api_version} webhook=present server=ok "
        "secret=match confirmation=match message_new=1 message_event=1"
    ), 0


def main() -> int:
    message, code = run()
    print(message)
    return code


if __name__ == "__main__":
    sys.exit(main())
