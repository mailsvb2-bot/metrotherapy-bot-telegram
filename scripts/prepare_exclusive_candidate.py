from __future__ import annotations

"""Prepare a private configuration for a user-approved same-bot trial.

Reads only the current immutable production process and a read-only
database snapshot. Does not stop services, contact providers, change prod,
create databases, or print credentials/identities.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_urlsafe
from time import time
from typing import Any

# An operator can use the sealed candidate venv to read production identity.
# Never import dependencies with bytecode writes enabled in that venv.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from scripts.check_candidate_isolation import IsolationError, _process_environment, validate_isolation

_PLATFORMS = frozenset({"telegram", "vk", "max"})
_COPIED = (
    "BOT_TOKEN", "TELEGRAM_BOT_USERNAME", "MAX_BOT_TOKEN", "MAX_WEBHOOK_SECRET",
    "MAX_BOT_NAME", "MAX_BOT_LINK_BASE", "MAX_API_BASE_URL", "MAX_CA_BUNDLE",
    "VK_GROUP_TOKEN", "VK_GROUP_ID", "VK_SECRET", "VK_API_VERSION", "MESSENGER_PUBLIC_BASE_URL",
)



@dataclass(frozen=True)
class OwnerVKReplayApproval:
    """One operator-confirmed historical replay, never an ingress actor."""

    actor: int
    event_ids: tuple[int, ...]
    event_key_hash: str
    payload_sha256: str


def _approval_from_payload(payload: Any, *, production_pid: int, sha: str | None,
                           now: int) -> OwnerVKReplayApproval:
    keys = {"mode", "production_pid", "candidate_sha", "issued_at", "expires_at",
            "actor", "event_ids", "event_key_hash", "payload_sha256"}
    if not isinstance(payload, dict) or set(payload) != keys:
        raise IsolationError("invalid owner VK replay approval")
    issued, expires = payload["issued_at"], payload["expires_at"]
    actor, ids = payload["actor"], payload["event_ids"]
    event_hash, digest = payload["event_key_hash"], payload["payload_sha256"]
    if (payload["mode"] != "owner-vk-replay-history" or not sha
            or payload["candidate_sha"] != sha
            or type(payload["production_pid"]) is not int or payload["production_pid"] != production_pid
            or production_pid <= 1 or type(issued) is not int or type(expires) is not int
            or not issued <= now < expires <= issued + 1800
            or type(actor) is not int or not 0 < actor <= 9223372036854775807
            or not isinstance(ids, list) or not 2 <= len(ids) <= 16
            or not all(type(i) is int and 0 < i <= 9223372036854775807 for i in ids)
            or ids != sorted(set(ids))
            or not isinstance(event_hash, str) or not re.fullmatch(r"[0-9a-f]{16}", event_hash)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise IsolationError("expired or mismatched owner VK replay approval")
    return OwnerVKReplayApproval(actor, tuple(ids), event_hash, digest)


def read_owner_vk_replay(path: Path, *, root: Path, production_pid: int) -> OwnerVKReplayApproval:
    from core.release_identity import read_release_identity

    # Both preparation and immediately-before-stop preflight independently
    # read this short-lived, root-controlled approval. It is never copied
    # into the candidate environment or used for provider ingress admission.
    parent = root.resolve() / "guard"
    if path != parent / "owner-vk-replay-approval.json":
        raise IsolationError("owner VK replay approval must be in the private candidate guard")
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise IsolationError("owner VK replay approval directory must be root controlled")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size > 4096):
                raise IsolationError("owner VK replay approval must be a private root-owned regular file")
            raw = file.read(4097)
        if len(raw) > 4096:
            raise IsolationError("owner VK replay approval is too large")
    finally:
        os.close(directory)
    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key, value in pairs:
            if key in fields:
                raise IsolationError("duplicate owner VK replay approval field")
            fields[key] = value
        return fields

    sha = read_release_identity(Path(__file__).resolve().parents[1])
    return _approval_from_payload(json.loads(raw, object_pairs_hook=unique_fields),
                                  production_pid=production_pid, sha=sha, now=int(time()))


def _verified_replay_ids(cur: Any, approval: OwnerVKReplayApproval, primary: int,
                         actors: dict[str, list[str]]) -> list[int]:
    if approval.actor == primary or str(approval.actor) == actors["vk"][0]:
        raise IsolationError("owner VK replay approval must identify a separate test profile")
    cur.execute("SELECT EXISTS(SELECT 1 FROM account_channel_identities WHERE platform='vk' AND external_user_id=%s)",
                (str(approval.actor),))
    if cur.fetchone()[0]:
        raise IsolationError("owner VK replay approval does not cover a linked account")
    cur.execute("SELECT id,user_id,name,event_type,source,payload,meta FROM events WHERE id=ANY(%s) ORDER BY id",
                (list(approval.event_ids),))
    rows = list(cur.fetchall())
    if tuple(row[0] for row in rows) != approval.event_ids:
        raise IsolationError("owner VK replay history has changed")
    for _, actor, name, event_type, source, payload, meta in rows:
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            metadata = json.loads(meta) if isinstance(meta, str) else meta
            digest = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"),
                                               ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        except (ValueError, TypeError) as exc:
            raise IsolationError("owner VK replay history is invalid") from exc
        if (actor != approval.actor or name != "messenger_payload_normalized"
                or event_type != name or source != "vk" or not isinstance(data, dict)
                or set(data) != {"action", "changed", "event_key_hash", "normalized_len", "raw_len"}
                or data != metadata or data["event_key_hash"] != approval.event_key_hash
                or digest != approval.payload_sha256):
            raise IsolationError("owner VK replay history does not exactly match approved normalization records")
    return list(approval.event_ids)

def select_actor(rows: list[tuple[int, str, str]]) -> tuple[int, dict[str, list[str]]]:
    candidates: dict[int, dict[str, list[str]]] = {}
    for primary, platform, external in rows:
        if platform not in _PLATFORMS or not re.fullmatch(r"[1-9][0-9]{0,19}", str(external)):
            continue
        candidates.setdefault(primary, {}).setdefault(platform, []).append(str(external))
    complete = [(primary, actors) for primary, actors in candidates.items()
                if set(actors) == _PLATFORMS and all(len(values) == 1 for values in actors.values())]
    if len(complete) != 1:
        raise IsolationError("cannot identify exactly one verified administrator across all three bots")
    return complete[0]


def read_designated_actor(prod: dict[str, str], approval: OwnerVKReplayApproval | None = None) -> dict[str, list[str]]:
    import psycopg

    admins = [int(value) for value in re.findall(r"[0-9]+", prod.get("ADMIN_IDS") or prod.get("ADMIN_ID", ""))]
    if not admins:
        raise IsolationError("the designated administration scope is unavailable")
    with psycopg.connect(prod["DATABASE_URL"], connect_timeout=5,
                         options="-c default_transaction_read_only=on -c statement_timeout=5000") as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()[:19]
            return read_actor_scope(cur, admins, cutoff, approval)


def read_actor_scope(cur: Any, admins: list[int], cutoff: str,
                     approval: OwnerVKReplayApproval | None = None) -> dict[str, list[str]]:
    cur.execute("""SELECT a.primary_user_id,i.platform,i.external_user_id
        FROM accounts a JOIN account_channel_identities i ON i.account_id=a.account_id
        WHERE a.primary_user_id=ANY(%s) AND a.status='active'
          AND i.verified_at IS NOT NULL AND i.platform IN ('telegram','vk','max')""", (admins,))
    primary, actors = select_actor(list(cur.fetchall()))
    # Messenger ingress logs the authenticated *external* ID before
    # resolving it to a canonical account. All other event types use
    # the canonical account ID. Never compare provider IDs across
    # channels or treat an unlinked raw event as the administrator.
    approved_ids = _verified_replay_ids(cur, approval, primary, actors) if approval else []
    query = """SELECT EXISTS(SELECT 1 FROM events
        WHERE user_id>0
          AND LEFT(REPLACE(COALESCE(created_at::text,' '),' ','T'),19)>=%s
          AND CASE WHEN name='messenger_payload_normalized' THEN
              user_id::text IS DISTINCT FROM CASE source
                  WHEN 'telegram' THEN %s WHEN 'vk' THEN %s WHEN 'max' THEN %s END
             ELSE user_id IS DISTINCT FROM %s END"""
    params: tuple[Any, ...] = (cutoff, actors["telegram"][0], actors["vk"][0], actors["max"][0], primary)
    if approved_ids:
        query += " AND (id IS NULL OR id <> ALL(%s))"
        params += (approved_ids,)
    cur.execute(query + ")", params)
    if cur.fetchone()[0]:
        raise IsolationError("another account has been active during the last 24 hours")
    return actors


def make_environment(prod: dict[str, str], *, root: Path, database_url: str,
                     actors: dict[str, list[str]], vk_confirmation: str, health_port: int) -> dict[str, str]:
    stage = {key: prod[key] for key in _COPIED if prod.get(key)}
    stage["BOT_TOKEN"] = prod.get("BOT_TOKEN") or prod.get("TELEGRAM_BOT_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", vk_confirmation):
        raise IsolationError("invalid VK confirmation value")
    root = root.resolve()
    stage.update(
        APP_ENV="stage", LOAD_DOTENV="0", METRO_DB_ENGINE="postgres", DATABASE_URL=database_url,
        ADMIN_IDS=actors["telegram"][0], TELEGRAM_TRANSPORT="polling", TELEGRAM_WEBHOOK_ENABLED="0",
        HEALTHCHECK_ENABLED="1", HEALTHCHECK_HOST="127.0.0.1",
        HEALTHCHECK_PORT=str(health_port), HEALTHCHECK_DIAGNOSTICS_TOKEN=token_urlsafe(32),
        MESSENGER_WEBHOOK_ENABLED="1", VK_WEBHOOK_ENABLED="1", MAX_WEBHOOK_ENABLED="1",
        MESSENGER_WEBHOOK_HOST="127.0.0.1",
        MESSENGER_WEBHOOK_PORT=prod.get("MESSENGER_WEBHOOK_PORT") or prod.get("WEBHOOK_PORT") or "8081",
        VK_CONFIRMATION_TOKEN=vk_confirmation,
        METRO_CANDIDATE_PROOF_ENABLED="1", METRO_CANDIDATE_PROOF_ACTORS=json.dumps(actors, separators=(",", ":")),
        METRO_CANDIDATE_EXCLUSIVE_REUSE="1", METRO_CANDIDATE_LEASE_PATH=str(root / "guard" / "lease.json"),
        METRO_WRITABLE_ROOT=str(root), METRO_DATA_DIR=str(root / "data"), METRO_LOGS_DIR=str(root / "logs"),
        METRO_RUNTIME_ROOT=str(root / "runtime"), MPLCONFIGDIR=str(root / "data" / "mpl"),
        LOG_PATH=str(root / "logs" / "candidate.log"), METRO_DB_PATH=str(root / "data" / "unused.db"),
        PAYMENT_HTTP_ENABLED="0", TELEGRAM_STARS_ENABLED="0", AI_ENABLED="0", PREWARM_ENABLED="0",
        PRIVACY_EXPORT_HTTP_ENABLED="0", GROWTH_AD_EXECUTION_ENABLED="0", SOVEREIGN_ENABLED="0",
    )
    stage.update(dict.fromkeys(("TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED",), "0"))
    validate_isolation(stage, prod, root, exclusive_reuse=True)
    return stage


def _read_private(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise IsolationError("input must be a private regular file")
    return path.read_text(encoding="utf-8").strip()


def write_environment(path: Path, env: dict[str, str]) -> None:
    if any("\n" in value or "\r" in value or "${" in value for value in env.values()):
        raise IsolationError("environment values may not contain line breaks or interpolation")
    data = "".join(f"{key}={json.dumps(value, ensure_ascii=False)}\n" for key, value in sorted(env.items()))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--production-pid", type=int, required=True)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--database-url-file", type=Path, required=True)
    parser.add_argument("--vk-confirmation-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--health-port", type=int, default=18082)
    parser.add_argument("--owner-vk-replay-approval", type=Path, help="exact root-approved historical VK replay records only")
    args = parser.parse_args()
    try:
        prod = _process_environment(args.production_pid)
        approval = (read_owner_vk_replay(args.owner_vk_replay_approval, root=args.candidate_root,
                                         production_pid=args.production_pid) if args.owner_vk_replay_approval else None)
        actors = read_designated_actor(prod, approval) if approval else read_designated_actor(prod)
        env = make_environment(prod, root=args.candidate_root, database_url=_read_private(args.database_url_file),
                               actors=actors, vk_confirmation=_read_private(args.vk_confirmation_file),
                               health_port=args.health_port)
        if not args.output.resolve().is_relative_to(args.candidate_root.resolve()):
            raise IsolationError("candidate config escapes the designated test root")
        write_environment(args.output, env)
    except IsolationError as exc:
        print(f"EXCLUSIVE_CANDIDATE_PREPARATION_BLOCKED: {exc}")
        return 2
    except (OSError, ValueError, KeyError) as exc:
        # Never echo configuration or connection strings from exceptions.
        print(f"EXCLUSIVE_CANDIDATE_PREPARATION_BLOCKED: {type(exc).__name__}")
        return 2
    except Exception as exc:  # validator: allow-wide-except
        print(f"EXCLUSIVE_CANDIDATE_PREPARATION_BLOCKED: {type(exc).__name__}")
        return 2
    print("EXCLUSIVE_CANDIDATE_CONFIG_PREPARED (original service unchanged)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
