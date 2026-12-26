"""Protected VK Ads OAuth lifecycle; explicit owner read probe only.

Official contract: https://ads.vk.ru/en/doc/api/info/Authorization.
Refresh invalidates the old access token. Persist a dispatch marker before a
single attempt and never repeat an ambiguous refresh. Storage primitives are
shared with the existing Yandex credential owner; no second secret store.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
import time
from typing import Any, Callable
from uuid import uuid4

import requests

from services.growth_yandex_oauth import OAuthBlocked, _atomic_json, _json_file, _lock, _private_directory, _token, _unique_pairs

_ENDPOINT = "https://ads.vk.ru/api/v2/oauth2/token.json"
_REFRESH_MARGIN = 300


def read_vk_json(response: Any, *, limit: int) -> dict[str, Any]:
    """Strict bounded response parsing; never persist or expose provider bodies."""
    try:
        if response.status_code != 200:
            raise ValueError("vk_read_http_unverified")
        data = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("vk_response_too_large")
        body = json.loads(bytes(data), object_pairs_hook=_unique_pairs)
        if not isinstance(body, dict) or body.get("error") or body.get("errors"):
            raise ValueError("vk_response_unverified")
        return body
    finally:
        response.close()


@dataclass(frozen=True)
class VKCredential:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: int
    attempt_id: str | None = field(default=None, repr=False)

    @property
    def read_allowed(self) -> bool:
        return self.expires_at > time.time()


def _lifetime(raw: Any) -> int:
    if isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]{0,8}", raw):
        raw = int(raw)
    if type(raw) is not int or not 1 <= raw <= 31536000:
        raise OAuthBlocked("vk_oauth_lifetime_invalid")
    return raw


def _parse(raw: dict[str, Any]) -> VKCredential:
    tokens = raw.get("tokens")
    issued = raw.get("obtained_at")
    if (not isinstance(tokens, dict) or type(issued) is not int or not 0 < issued <= int(time.time())
            or str(tokens.get("token_type", "")).casefold() != "bearer"):
        raise OAuthBlocked("vk_oauth_file_invalid")
    attempt = raw.get("refresh_attempt_id")
    if attempt is not None and (not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)):
        raise OAuthBlocked("vk_oauth_file_invalid")
    return VKCredential(_token(raw.get("client_id")), _token(raw.get("client_secret")),
                        _token(tokens.get("access_token")), _token(tokens.get("refresh_token")),
                        issued + _lifetime(tokens.get("expires_in")), attempt)


def _snapshot(directory: int, name: str) -> tuple[dict[str, Any], VKCredential, bool]:
    raw = _json_file(directory, name)
    if raw is None:
        raise OAuthBlocked("vk_oauth_file_missing")
    credential = _parse(raw)
    marker = _json_file(directory, name + ".refresh", optional=True)
    if marker is not None:
        attempt = marker.get("attempt_id")
        if (not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)
                or set(marker) != {"attempt_id", "reason"} or marker["reason"] != "refresh_outcome_ambiguous"):
            raise OAuthBlocked("vk_oauth_refresh_marker_invalid")
        if credential.attempt_id != attempt:
            raise OAuthBlocked("vk_oauth_refresh_outcome_ambiguous")
    return raw, credential, marker is not None


class _AuthorityLost(RuntimeError):
    """Keep role denial distinct from OS PermissionError in shared file storage."""


def load_vk_oauth(*, refresh_if_expiring: bool = False, authorize: Callable[[], None] | None = None,
                  transport: Callable[..., Any] | None = None) -> VKCredential:
    def checked_authorize() -> None:
        if authorize is None:
            raise OAuthBlocked("vk_oauth_refresh_requires_owner")
        try:
            authorize()
        except PermissionError:
            raise _AuthorityLost from None
    try:
        return _load_vk_oauth(refresh_if_expiring=refresh_if_expiring,
                              authorize=checked_authorize if authorize is not None else None, transport=transport)
    except _AuthorityLost:
        raise PermissionError("Нет права на это действие.") from None


def _load_vk_oauth(*, refresh_if_expiring: bool = False, authorize: Callable[[], None] | None = None,
                  transport: Callable[..., Any] | None = None) -> VKCredential:
    path = os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip()
    if not path:
        raise OAuthBlocked("vk_oauth_not_configured")
    with _private_directory(path) as (directory, name):
        if not refresh_if_expiring:
            _, credential, _ = _snapshot(directory, name)
            return credential
        if authorize is None:
            raise OAuthBlocked("vk_oauth_refresh_requires_owner")
        # Never inspect an in-flight marker outside the refresh lock. A
        # concurrent explicit caller must wait for the owner of the only
        # dispatched rotation, then consume its committed token. A marker
        # still unmatched after gaining the lock genuinely remains unknown.
        authorize()
        with _lock(directory, name):
            authorize()
            if path != os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip():
                raise OAuthBlocked("vk_oauth_configuration_changed")
            raw, credential, completed_marker = _snapshot(directory, name)
            if completed_marker:
                os.unlink(name + ".refresh", dir_fd=directory)
                os.fsync(directory)
            if credential.expires_at > time.time() + _REFRESH_MARGIN:
                return credential
            authorize()
            if path != os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip():
                raise OAuthBlocked("vk_oauth_configuration_changed")
            attempt = uuid4().hex
            _atomic_json(directory, name + ".refresh", {"attempt_id": attempt, "reason": "refresh_outcome_ambiguous"})
            issued = int(time.time())
            try:
                response = (transport or requests.post)(_ENDPOINT, data={
                    "grant_type": "refresh_token", "refresh_token": credential.refresh_token,
                    "client_id": credential.client_id, "client_secret": credential.client_secret,
                }, timeout=(3, 10), allow_redirects=False, stream=True)
                tokens = read_vk_json(response, limit=32768)
                updated = {"client_id": credential.client_id, "client_secret": credential.client_secret,
                           "tokens": {"access_token": _token(tokens.get("access_token")),
                                      "refresh_token": _token(tokens.get("refresh_token")),
                                      "expires_in": _lifetime(tokens.get("expires_in")),
                                      "token_type": tokens.get("token_type")},
                           "obtained_at": issued, "refresh_attempt_id": attempt}
                parsed = _parse(updated)
                if _json_file(directory, name) != raw:
                    raise ValueError
                _atomic_json(directory, name, updated)
                os.unlink(name + ".refresh", dir_fd=directory)
                os.fsync(directory)
            except (ValueError, OSError, OverflowError):
                # The original file and durable marker survive a lost reply.
                raise OAuthBlocked("vk_oauth_refresh_outcome_ambiguous") from None
            # Persist a successful rotation even if authority changed mid-call,
            # then refuse subsequent provider reads for the revoked owner.
            authorize()
            if path != os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip():
                raise OAuthBlocked("vk_oauth_configuration_changed")
            return parsed
