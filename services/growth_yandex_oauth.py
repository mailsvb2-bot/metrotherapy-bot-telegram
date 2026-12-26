"""One protected OAuth credential owner for Direct and Metrika.

Official refresh contract: https://yandex.ru/dev/id/doc/ru/tokens/refresh-client.
A lost reply is not a license to rotate the same refresh token again.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

import requests

_ENDPOINT = "https://oauth.yandex.ru/token"
_MARGIN = timedelta(minutes=5)
_MAX_FILE = 32768


class OAuthBlocked(ValueError):
    """Fixed, redacted credential failure; never expose response bodies."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,8192}", value):
        raise OAuthBlocked("oauth_credential_invalid")
    return value


def _utc(value: Any) -> datetime | None:
    try:
        if not isinstance(value, str) or "T" not in value:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class OAuthCredential:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
    source: str = "env"
    pending_reason: str | None = None
    attempt_id: str | None = field(default=None, repr=False)
    client_id: str | None = field(default=None, repr=False)
    scopes: tuple[str, ...] = ()

    @property
    def read_allowed(self) -> bool:
        return self.expires_at is None or self.expires_at > _now()

    @property
    def write_lifecycle_ready(self) -> bool:
        return bool(self.read_allowed and not self.pending_reason and self.expires_at
                    and self.expires_at > _now() + _MARGIN)

    def safe_status(self) -> dict[str, Any]:
        state = ("REAUTHORIZATION_REQUIRED" if self.pending_reason == "reauthorization_required" else
                 "TOKEN_EXPIRED" if self.expires_at is not None and self.expires_at <= _now() else
                 "TOKEN_EXPIRING" if self.expires_at is not None and self.expires_at <= _now() + _MARGIN else
                 "CONNECTED" if self.expires_at is not None else "READ_ONLY")
        if self.pending_reason == "refresh_outcome_ambiguous":
            state = "PROVIDER_UNAVAILABLE"
        return {"configured": True, "state": state, "access_mode": "WRITE_READY" if self.write_lifecycle_ready else "READ_ONLY",
                "expiry_verified": self.expires_at is not None, "refresh_configured": bool(
                    self.refresh_token and os.getenv("GROWTH_YANDEX_OAUTH_CLIENT_ID", "").strip()
                    and os.getenv("GROWTH_YANDEX_OAUTH_CLIENT_SECRET_FILE", "").strip()),
                "read_allowed": self.read_allowed, "write_lifecycle_ready": self.write_lifecycle_ready,
                "provider_verified": False, "reason": self.pending_reason or
                ("expiry_unknown" if self.expires_at is None else None)}


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise OAuthBlocked("oauth_file_invalid")
        result[key] = value
    return result


@contextmanager
def _private_directory(path: str) -> Iterator[tuple[int, str]]:
    """Open path components without symlinks; require a private owned final directory."""
    value = Path(path)
    if not value.is_absolute() or value.name in {"", ".", ".."} or ".." in value.parts:
        raise OAuthBlocked("oauth_file_path_invalid")
    if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "geteuid")):
        raise OAuthBlocked("oauth_protected_file_unsupported")
    fd = -1
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", flags)
        for part in value.parts[1:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                raise OAuthBlocked("oauth_file_directory_not_private")
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise OAuthBlocked("oauth_file_directory_not_private")
        yield fd, value.name
    except OSError:
        raise OAuthBlocked("oauth_file_unavailable") from None
    finally:
        if fd >= 0:
            os.close(fd)


def _check_file(fd: int) -> None:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or info.st_nlink != 1):
        raise OAuthBlocked("oauth_file_not_private")


def _private_bytes(directory: int, name: str, *, optional: bool = False) -> bytes | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        if optional:
            return None
        raise OAuthBlocked("oauth_file_missing") from None
    except OSError:
        raise OAuthBlocked("oauth_file_unavailable") from None
    try:
        _check_file(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read(_MAX_FILE + 1)
        if len(content) > _MAX_FILE:
            raise OAuthBlocked("oauth_file_invalid")
        return content
    finally:
        os.close(fd)


def _json_file(directory: int, name: str, *, optional: bool = False) -> dict[str, Any] | None:
    content = _private_bytes(directory, name, optional=optional)
    if content is None:
        return None
    try:
        result = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_pairs)
        if not isinstance(result, dict):
            raise OAuthBlocked("oauth_file_invalid")
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise OAuthBlocked("oauth_file_invalid") from None


def _atomic_json(directory: int, name: str, value: dict[str, Any]) -> None:
    temp = ".oauth-" + uuid4().hex
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(fd)
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass


@contextmanager
def _lock(directory: int, name: str) -> Iterator[None]:
    try:
        import fcntl
    except ImportError:
        raise OAuthBlocked("oauth_refresh_lock_unsupported") from None
    fd = os.open(name + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    try:
        _check_file(fd)
        deadline = time.monotonic() + 15
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OAuthBlocked("oauth_refresh_busy") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _scope_metadata(raw_scope: Any) -> tuple[str, ...]:
    if raw_scope is None:
        return ()
    if not isinstance(raw_scope, str) or len(raw_scope) > 4096:
        raise OAuthBlocked("oauth_scope_metadata_invalid")
    pieces = raw_scope.split()
    if any(not re.fullmatch(r"[A-Za-z0-9_:./-]{1,128}", piece) for piece in pieces):
        raise OAuthBlocked("oauth_scope_metadata_invalid")
    return tuple(sorted(set(pieces)))


def _parse_credential(raw: dict[str, Any]) -> OAuthCredential:
    access = _token(raw.get("access_token"))
    refresh = _token(raw["refresh_token"]) if raw.get("refresh_token") is not None else None
    if str(raw.get("token_type") or "").lower() != "bearer":
        raise OAuthBlocked("oauth_token_type_invalid")
    issued = _utc(raw.get("issued_at"))
    explicit = _utc(raw.get("expires_at"))
    seconds = raw.get("expires_in")
    try:
        calculated = issued + timedelta(seconds=seconds) if issued and type(seconds) is int and 0 < seconds <= 315360000 else None
    except OverflowError:
        calculated = None
    expiry = explicit or calculated
    if (("issued_at" in raw and not issued) or ("expires_at" in raw and not explicit)
            or (issued and issued > _now()) or (explicit and calculated and explicit != calculated)):
        expiry = None
    attempt = raw.get("refresh_attempt_id")
    client = raw.get("client_id")
    if attempt is not None and (not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt)):
        raise OAuthBlocked("oauth_file_invalid")
    if client is not None and (not isinstance(client, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client)):
        raise OAuthBlocked("oauth_file_invalid")
    # Scope is provider-issued credential metadata, not an operator/UI guess.
    # An omitted scope remains unknown (empty). Never broaden a scope on refresh.
    scopes = _scope_metadata(raw.get("scope"))
    return OAuthCredential(access, refresh, expiry, "file", attempt_id=attempt, client_id=client, scopes=scopes)


def _snapshot(directory: int, name: str) -> tuple[dict[str, Any], OAuthCredential, dict[str, Any] | None]:
    raw = _json_file(directory, name)
    if raw is None:
        raise OAuthBlocked("oauth_file_missing")
    credential = _parse_credential(raw)
    marker = _json_file(directory, name + ".refresh", optional=True)
    if marker is not None:
        attempt = marker.get("attempt_id")
        if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
            raise OAuthBlocked("oauth_refresh_marker_invalid")
        if credential.attempt_id != attempt:
            reason = marker.get("reason")
            if reason not in {"refresh_outcome_ambiguous", "reauthorization_required", "refresh_configuration_invalid"}:
                raise OAuthBlocked("oauth_refresh_marker_invalid")
            credential = replace(credential, pending_reason=reason)
    return raw, credential, marker


def _refresh_client(credential: OAuthCredential) -> tuple[str, str] | None:
    client = os.getenv("GROWTH_YANDEX_OAUTH_CLIENT_ID", "").strip()
    path = os.getenv("GROWTH_YANDEX_OAUTH_CLIENT_SECRET_FILE", "").strip()
    if not client or not path or not credential.refresh_token:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", client) or credential.client_id not in (None, client):
        raise OAuthBlocked("oauth_refresh_client_mismatch")
    with _private_directory(path) as (directory, name):
        value = _private_bytes(directory, name)
    try:
        secret = _token(value.decode("utf-8").strip() if value is not None else "")
    except UnicodeError:
        raise OAuthBlocked("oauth_refresh_client_invalid") from None
    return client, secret


def load_yandex_oauth(*, refresh_if_expiring: bool = True,
                       transport: Callable[..., Any] | None = None, refresh_unknown: bool = False) -> OAuthCredential:
    """Resolve protected token; unknown lifetime never guessed from mtime.

    Routine loads refresh only known near-expired/expired tokens. Explicit
    maintenance can request refresh_unknown; an unresolved marker never retries.
    No OAuth authorization flow or spend operation is performed here.
    """
    path = os.getenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", "").strip()
    if not path:
        token = os.getenv("GROWTH_YANDEX_TOKEN", "").strip()
        if not token:
            raise OAuthBlocked("oauth_not_configured")
        return OAuthCredential(_token(token), expires_at=_utc(os.getenv("GROWTH_YANDEX_TOKEN_EXPIRES_AT", "")),
                               scopes=_scope_metadata(os.getenv("GROWTH_YANDEX_TOKEN_SCOPE")))
    with _private_directory(path) as (directory, name):
        raw, credential, marker = _snapshot(directory, name)
        needs_refresh = refresh_if_expiring and (credential.expires_at is not None
            and credential.expires_at <= _now() + _MARGIN or refresh_unknown and credential.expires_at is None)
        if not needs_refresh:
            return credential
        # A marker observed before taking the lock may describe an in-flight
        # refresh, not an ambiguous final outcome. Active callers must join
        # the same lock and re-read its committed outcome. Passive status
        # calls above remain nonblocking and cannot authorize writes.
        if not credential.pending_reason:
            try:
                if _refresh_client(credential) is None:
                    return credential
            except OAuthBlocked:
                return replace(credential, pending_reason="refresh_configuration_invalid")
        with _lock(directory, name):
            raw, credential, marker = _snapshot(directory, name)
            if marker is not None and credential.attempt_id == marker["attempt_id"]:
                # Crash occurred after the atomic token-file commit, before marker cleanup.
                os.unlink(name + ".refresh", dir_fd=directory)
                os.fsync(directory)
            if credential.pending_reason or (credential.expires_at is not None and credential.expires_at > _now() + _MARGIN):
                return credential
            try:
                client_config = _refresh_client(credential)
            except OAuthBlocked:
                return replace(credential, pending_reason="refresh_configuration_invalid")
            if client_config is None:
                return credential
            client, secret = client_config
            attempt = uuid4().hex
            marker = {"attempt_id": attempt, "reason": "refresh_outcome_ambiguous"}
            _atomic_json(directory, name + ".refresh", marker)
            # Issuance bound is before request, not after response: conservative lifetime.
            issued = _now()
            try:
                result = (transport or requests.post)(_ENDPOINT, data={"grant_type": "refresh_token",
                    "refresh_token": credential.refresh_token, "client_id": client, "client_secret": secret},
                    timeout=(3, 10), allow_redirects=False)
                response = result.json()
                if not isinstance(response, dict):
                    raise ValueError
                if result.status_code != 200 or response.get("error"):
                    error = response.get("error")
                    reason = ("reauthorization_required" if error == "invalid_grant" and result.status_code in {400, 401}
                              else "refresh_configuration_invalid" if error in {"invalid_client", "unauthorized_client"}
                              else "refresh_outcome_ambiguous")
                    _atomic_json(directory, name + ".refresh", {**marker, "reason": reason})
                    return replace(credential, pending_reason=reason)
                seconds = response.get("expires_in")
                if type(seconds) is not int or not 0 < seconds <= 315360000:
                    raise ValueError
                updated = {"access_token": _token(response.get("access_token")),
                           "refresh_token": _token(response.get("refresh_token")),
                           "expires_in": seconds, "token_type": response.get("token_type"),
                           "issued_at": issued.isoformat(), "expires_at": (issued + timedelta(seconds=seconds)).isoformat(),
                           "client_id": client, "refresh_attempt_id": attempt}
                # OAuth refresh may narrow scope; if scope is omitted, the
                # grant's previous known scope is retained per OAuth contract.
                if "scope" in response:
                    updated["scope"] = response["scope"]
                elif credential.scopes:
                    updated["scope"] = " ".join(credential.scopes)
                parsed = _parse_credential(updated)
                if "scope" in response and credential.scopes and not set(parsed.scopes) <= set(credential.scopes):
                    raise ValueError
                if parsed.expires_at is None or _json_file(directory, name) != raw:
                    raise ValueError
                _atomic_json(directory, name, updated)
                os.unlink(name + ".refresh", dir_fd=directory)
                os.fsync(directory)
                return parsed
            except (ValueError, OSError, OverflowError):
                # requests.RequestException derives from OSError. Marker is already
                # durable: never blindly retry a lost response.
                return replace(credential, pending_reason="refresh_outcome_ambiguous")
