from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Iterator
from weakref import WeakValueDictionary

from core.time_utils import utc_now
from services.db import db, tx

_DEFAULT_TOKEN_MAX_AGE_SEC = 30 * 24 * 60 * 60
_log = logging.getLogger(__name__)
# Both the prewarm and durable send use this cache owner. A lock exists only
# while a coroutine holds or awaits it; different assets can upload in parallel.
_upload_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str, str, str], asyncio.Lock] = WeakValueDictionary()


@contextmanager
def media_delivery_phase(platform: str, media_type: str, phase: str) -> Iterator[None]:
    """Record wall time with bounded operation labels, never IDs/URLs/tokens."""
    started = time.perf_counter()
    completed = False
    try:
        yield
        completed = True
    finally:
        _log.info(
            "messenger_media_phase platform=%s media_type=%s phase=%s status=%s elapsed_ms=%d",
            platform, media_type, phase, "ok" if completed else "failed",
            int((time.perf_counter() - started) * 1000),
        )


@asynccontextmanager
async def media_upload_lock(platform: str, path: Path, *, media_type: str) -> AsyncIterator[None]:
    key = (asyncio.get_running_loop(), platform, build_asset_key(path), media_type)
    lock = _upload_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _upload_locks[key] = lock
    # Acquire explicitly so the wait measurement excludes the upload itself.
    with media_delivery_phase(platform, media_type, "cache_wait"):
        await lock.acquire()
    try:
        yield
    finally:
        lock.release()



@dataclass(frozen=True)
class MediaAssetToken:
    platform: str
    asset_key: str
    asset_path: Path
    asset_mtime: float
    asset_size: int
    remote_token: str
    media_type: str


def _snapshot(path: Path) -> tuple[float, int]:
    stat = path.stat()
    return float(stat.st_mtime), int(stat.st_size)


def build_asset_key(path: Path) -> str:
    try:
        return path.resolve().as_posix()
    except OSError:
        return str(path)


def _token_max_age_sec(platform: str) -> int:
    platform_name = str(platform or "").strip().upper()
    raw = (
        os.getenv(f"{platform_name}_MEDIA_TOKEN_MAX_AGE_SEC")
        or os.getenv("MESSENGER_MEDIA_TOKEN_MAX_AGE_SEC")
        or str(_DEFAULT_TOKEN_MAX_AGE_SEC)
    ).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TOKEN_MAX_AGE_SEC
    return min(max(value, 0), 365 * 24 * 60 * 60)


def _token_expired(updated_at: object, *, max_age_sec: int) -> bool:
    if max_age_sec <= 0:
        return False
    try:
        parsed = datetime.fromisoformat(str(updated_at or ""))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age = (utc_now() - parsed.astimezone(timezone.utc)).total_seconds()
    return age < 0 or age > max_age_sec


def invalidate_media_token(platform: str, path: Path, *, media_type: str = "audio", expected_remote_token: str | None = None) -> bool:
    """Invalidate only the token actually rejected by the provider, if supplied."""
    asset_key = build_asset_key(path)
    with db() as conn:
        with tx(conn):
            params = (str(platform), asset_key, str(media_type))
            if expected_remote_token is None:
                cursor = conn.execute("DELETE FROM messenger_media_assets WHERE platform=? AND asset_key=? AND media_type=?", params)
            else:
                cursor = conn.execute("DELETE FROM messenger_media_assets WHERE platform=? AND asset_key=? AND media_type=? AND remote_token=?", (*params, expected_remote_token))
    return int(getattr(cursor, "rowcount", 0) or 0) > 0


def get_cached_media_token(platform: str, path: Path, *, media_type: str = "audio") -> MediaAssetToken | None:
    if not path.exists() or not path.is_file():
        return None
    asset_key = build_asset_key(path)
    mtime, size = _snapshot(path)
    with db() as conn:
        row = conn.execute(
            """
            SELECT platform, asset_key, asset_path, asset_mtime, asset_size,
                   remote_token, media_type, updated_at
            FROM messenger_media_assets
            WHERE platform=? AND asset_key=? AND media_type=?
            """.strip(),
            (str(platform), asset_key, str(media_type)),
        ).fetchone()
        if row is None:
            return None
        stale_file = float(row["asset_mtime"]) != float(mtime) or int(row["asset_size"]) != int(size)
        expired = _token_expired(
            row["updated_at"],
            max_age_sec=_token_max_age_sec(str(platform)),
        )
        if stale_file or expired or not str(row["remote_token"] or "").strip():
            with tx(conn):
                conn.execute(
                    "DELETE FROM messenger_media_assets WHERE platform=? AND asset_key=? AND media_type=? AND remote_token=? AND updated_at=?",
                    (str(platform), asset_key, str(media_type), row["remote_token"], row["updated_at"]),
                )
            return None
        now = utc_now().replace(microsecond=0).isoformat()
        with tx(conn):
            conn.execute(
                "UPDATE messenger_media_assets SET last_used_at=? WHERE platform=? AND asset_key=? AND media_type=? AND remote_token=? AND updated_at=?",
                (now, str(platform), asset_key, str(media_type), row["remote_token"], row["updated_at"]),
            )
    return MediaAssetToken(
        platform=str(row["platform"]),
        asset_key=str(row["asset_key"]),
        asset_path=Path(str(row["asset_path"])),
        asset_mtime=float(row["asset_mtime"]),
        asset_size=int(row["asset_size"]),
        remote_token=str(row["remote_token"]),
        media_type=str(row["media_type"]),
    )


def store_media_token(platform: str, path: Path, remote_token: str, *, media_type: str = "audio") -> MediaAssetToken:
    clean_token = str(remote_token or "").strip()
    if not clean_token:
        raise ValueError("remote media token is required")
    asset_key = build_asset_key(path)
    mtime, size = _snapshot(path)
    now = utc_now().replace(microsecond=0).isoformat()
    with db() as conn:
        with tx(conn):
            conn.execute(
                """
                INSERT INTO messenger_media_assets(
                    platform, asset_key, asset_path, asset_mtime, asset_size,
                    remote_token, media_type, created_at, updated_at, last_used_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(platform, asset_key, media_type) DO UPDATE SET
                    asset_path=excluded.asset_path,
                    asset_mtime=excluded.asset_mtime,
                    asset_size=excluded.asset_size,
                    remote_token=excluded.remote_token,
                    media_type=excluded.media_type,
                    updated_at=excluded.updated_at,
                    last_used_at=excluded.last_used_at
                """.strip(),
                (
                    str(platform),
                    asset_key,
                    str(path),
                    float(mtime),
                    int(size),
                    clean_token,
                    str(media_type),
                    now,
                    now,
                    now,
                ),
            )
    return MediaAssetToken(
        platform=str(platform),
        asset_key=asset_key,
        asset_path=path,
        asset_mtime=float(mtime),
        asset_size=int(size),
        remote_token=clean_token,
        media_type=str(media_type),
    )
