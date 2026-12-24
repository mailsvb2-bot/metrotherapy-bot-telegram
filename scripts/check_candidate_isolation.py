from __future__ import annotations

"""Read-only deployment preflight; never sources env files or prints values.

Compare the proposed stage environment with the *running* production process,
not a stale checkout or sample dotenv file. A successful configuration check
is not proof of provider identity, database grants, or a deployed candidate.
"""

import argparse
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from dotenv.parser import parse_stream


class IsolationError(RuntimeError):
    pass


def _required(env: dict[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise IsolationError(f"missing {key}")
    return value


def _parse_candidate(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise IsolationError("candidate environment must be a private regular file (0600)")
    result: dict[str, str] = {}
    with path.open(encoding="utf-8") as source:
        for binding in parse_stream(source):
            if binding.error:
                raise IsolationError("candidate environment has an invalid or duplicate assignment")
            if binding.key is not None:
                value = binding.value
                if binding.key in result or value is None:
                    raise IsolationError("candidate environment has an invalid or duplicate assignment")
                if "${" in value:
                    raise IsolationError("candidate environment may not interpolate other credentials")
                result[binding.key] = value
    return result


def _process_environment(pid: int) -> dict[str, str]:
    if pid <= 1:
        raise IsolationError("production process PID is invalid")
    parts = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    result = {}
    for item in parts:
        if b"=" in item:
            key, value = item.split(b"=", 1)
            result[key.decode()] = value.decode()
    cwd = Path(f"/proc/{pid}/cwd").resolve()
    runtime = Path(result.get("METRO_RUNTIME_ROOT") or "/var/lib/metrotherapy/runtime").resolve()
    _verify_running_release(cwd, runtime)
    return result


def _root_owned_sealed(path: Path) -> bool:
    info = path.lstat()
    return info.st_uid == 0 and not path.is_symlink() and not info.st_mode & 0o022


def _verify_running_release(cwd: Path, runtime: Path) -> None:
    from core.release_identity import read_release_identity
    from scripts.immutable_release import resolve_link

    identity = read_release_identity(cwd)
    if identity is None:
        raise IsolationError("PID is not running a canonical immutable Metrotherapy release")
    if cwd.parent == runtime / "releases":
        return
    # The canonical recovery owner builds a fresh, sealed generation, then
    # atomically points current at it. A recovery artifact is not a stale
    # checkout: require the actual process, root-controlled current link,
    # exact generation path and full existing release-manager validation.
    recovery = runtime / "recovery-releases"
    generation = cwd.parent
    current = runtime / "current"
    try:
        if (generation.parent != recovery or not re.fullmatch(r"generation-[A-Za-z0-9._-]+", generation.name)
                or not current.is_symlink() or current.lstat().st_uid != 0
                or not all(_root_owned_sealed(path) for path in (runtime, recovery, generation, cwd, cwd / ".release.json"))):
            raise ValueError("untrusted recovery generation")
        try:
            current_target = current.resolve(strict=True)
        except RuntimeError as exc:
            # Python 3.12 Path.resolve may raise RuntimeError for a symlink loop.
            raise ValueError("recovery link cannot be resolved") from exc
        if current_target != cwd:
            raise ValueError("untrusted recovery target")
        active = resolve_link(current, required=True)
        if active is None or active.sha != identity or Path(active.path) != cwd:
            raise ValueError("recovery identity mismatch")
    except (OSError, ValueError) as exc:
        raise IsolationError("PID is not running a canonical immutable Metrotherapy release") from exc


def _db_identity(env: dict[str, str]) -> tuple[str, str]:
    try:
        parsed = urlsplit(_required(env, "DATABASE_URL"))
        database, username = unquote(parsed.path.lstrip("/")), unquote(parsed.username or "")
    except ValueError as exc:
        raise IsolationError("invalid database configuration") from exc
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not username or not database or "/" in database:
        raise IsolationError("an explicit PostgreSQL database and login are required")
    if any(key not in {"sslmode", "connect_timeout"} for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise IsolationError("database URI contains unverified connection options")
    return database, username


def _distinct(stage: dict[str, str], prod: dict[str, str], key: str, *, alias: str | None = None) -> None:
    candidate = _required(stage, key)
    observed = prod.get(key, "").strip() or (prod.get(alias, "").strip() if alias else "")
    if key in {"TELEGRAM_BOT_USERNAME", "MAX_BOT_NAME"}:
        candidate, observed = candidate.lstrip("@"), observed.lstrip("@")
    if key == "VK_GROUP_ID":
        if not (candidate.isascii() and candidate.isdecimal() and observed.isascii() and observed.isdecimal()):
            raise IsolationError("VK group IDs must be explicit numeric identities")
        candidate, observed = str(int(candidate)), str(int(observed))
        if candidate == "0" or observed == "0":
            raise IsolationError("VK group IDs must be nonzero")
    if key == "BOT_TOKEN":
        candidate_id, sep1, secret1 = candidate.partition(":")
        observed_id, sep2, secret2 = observed.partition(":")
        if not (sep1 and sep2 and candidate_id.isascii() and candidate_id.isdecimal() and observed_id.isascii()
                and observed_id.isdecimal() and secret1 and secret2):
            raise IsolationError("Telegram bot identities cannot be established from their tokens")
        if int(candidate_id) == int(observed_id):
            raise IsolationError("a rotated token is still the same Telegram bot")
    if key == "MAX_BOT_LINK_BASE":
        def identity(link: str) -> tuple[str, str]:
            parsed = urlsplit(link)
            path = unquote(parsed.path).strip("/").removesuffix("/{payload}")
            if parsed.scheme != "https" or not parsed.hostname or not path or parsed.username or parsed.password:
                raise IsolationError("MAX bot links must name explicit HTTPS identities")
            # Ignore query/fragment deep-link payloads: they do not name a different bot.
            return parsed.hostname.casefold(), path.casefold()
        if identity(candidate) == identity(observed):
            raise IsolationError("candidate MAX link identifies the production bot")
    if not observed or candidate.casefold() == observed.casefold():
        raise IsolationError(f"candidate {key} must differ from known production identity")


def _path_inside(path: str, root: Path) -> bool:
    value = Path(path)
    return value.is_absolute() and value.resolve().is_relative_to(root)


def _port(env: dict[str, str], key: str, default: str = "") -> int:
    value = env.get(key) or default
    if not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise IsolationError(f"invalid or missing {key}")
    return int(value)


def validate_isolation(stage: dict[str, str], prod: dict[str, str], candidate_root: Path, *, exclusive_reuse: bool = False) -> None:
    if (stage.get("METRO_CANDIDATE_EXCLUSIVE_REUSE") == "1") != exclusive_reuse:
        raise IsolationError("exclusive reuse requires explicit separate validation")
    if stage.get("APP_ENV") != "stage" or prod.get("APP_ENV") not in {"prod", "production"}:
        raise IsolationError("expected explicit stage and running production environments")
    if stage.get("METRO_CANDIDATE_PROOF_ENABLED") != "1":
        raise IsolationError("candidate chat proof is not enabled")
    if stage.get("METRO_DB_ENGINE") != "postgres":
        raise IsolationError("candidate must exercise PostgreSQL, not SQLite")
    candidate_db, candidate_login = _db_identity(stage)
    prod_db, prod_login = _db_identity(prod)
    if candidate_db.casefold() == prod_db.casefold() or candidate_login.casefold() == prod_login.casefold():
        raise IsolationError("candidate requires a separate database AND login")
    root = candidate_root.resolve()
    forbidden = [Path("/var/lib/metrotherapy"), Path("/etc/metrotherapy"), Path("/root/metrotherapy")]
    for key in ("METRO_WRITABLE_ROOT", "METRO_DATA_DIR", "METRO_LOGS_DIR", "METRO_RUNTIME_ROOT", "MPLCONFIGDIR"):
        if prod.get(key):
            forbidden.append(Path(prod[key]).resolve())
    if not candidate_root.is_absolute() or root == Path("/") or any(root.is_relative_to(p) or p.is_relative_to(root) for p in forbidden):
        raise IsolationError("candidate state root overlaps production")
    for key in ("METRO_WRITABLE_ROOT", "METRO_DATA_DIR", "METRO_LOGS_DIR", "METRO_RUNTIME_ROOT", "MPLCONFIGDIR", "LOG_PATH", "METRO_DB_PATH"):
        if not _path_inside(_required(stage, key), root):
            raise IsolationError(f"{key} escapes isolated candidate state root")
    if exclusive_reuse:
        # Same provider identities are allowed only for a separately
        # authorized maintenance trial. Runtime requires a root-controlled,
        # exact-SHA, expiring lease and proof that the original PID is gone.
        for key in ("BOT_TOKEN", "TELEGRAM_BOT_USERNAME", "MAX_BOT_TOKEN", "MAX_WEBHOOK_SECRET", "VK_GROUP_TOKEN", "VK_GROUP_ID", "VK_SECRET"):
            observed = prod.get(key, "").strip() or (prod.get("TELEGRAM_BOT_TOKEN", "").strip() if key == "BOT_TOKEN" else "")
            if not observed or _required(stage, key) != observed:
                raise IsolationError(f"exclusive candidate {key} must match the designated bot")
        for key in ("MAX_BOT_NAME", "MAX_BOT_LINK_BASE"):
            if prod.get(key, "").strip() and _required(stage, key) != prod[key].strip():
                raise IsolationError("exclusive candidate MAX identity differs")
        if not (prod.get("MAX_BOT_NAME", "").strip() or prod.get("MAX_BOT_LINK_BASE", "").strip()):
            raise IsolationError("production MAX identity is unknown")
        if not _path_inside(_required(stage, "METRO_CANDIDATE_LEASE_PATH"), root):
            raise IsolationError("exclusive candidate lease escapes isolated state")
    else:
        for key in ("BOT_TOKEN", "TELEGRAM_BOT_USERNAME", "MAX_BOT_TOKEN", "MAX_WEBHOOK_SECRET", "VK_GROUP_TOKEN", "VK_GROUP_ID", "VK_SECRET"):
            _distinct(stage, prod, key, alias="TELEGRAM_BOT_TOKEN" if key == "BOT_TOKEN" else None)
        # Existing deployments may identify a MAX bot only by its public link.
        # Require the known production identity form; a different token alone is
        # not proof that a rotated credential names a different bot.
        if prod.get("MAX_BOT_NAME", "").strip():
            _distinct(stage, prod, "MAX_BOT_NAME")
        if prod.get("MAX_BOT_LINK_BASE", "").strip():
            _distinct(stage, prod, "MAX_BOT_LINK_BASE")
        elif not prod.get("MAX_BOT_NAME", "").strip():
            raise IsolationError("production MAX identity is unknown")
    _required(stage, "HEALTHCHECK_DIAGNOSTICS_TOKEN")
    if prod.get("HEALTHCHECK_DIAGNOSTICS_TOKEN", "").strip():
        _distinct(stage, prod, "HEALTHCHECK_DIAGNOSTICS_TOKEN")
    _required(stage, "VK_CONFIRMATION_TOKEN")
    if stage.get("TELEGRAM_BOT_TOKEN", "") not in {"", stage["BOT_TOKEN"]}:
        raise IsolationError("Telegram token alias conflicts with candidate token")
    if stage.get("TELEGRAM_TRANSPORT") != "polling" or stage.get("TELEGRAM_WEBHOOK_ENABLED") != "0":
        raise IsolationError("candidate Telegram must use its own polling bot")
    if any(stage.get(key) != "1" for key in ("MESSENGER_WEBHOOK_ENABLED", "VK_WEBHOOK_ENABLED", "MAX_WEBHOOK_ENABLED", "HEALTHCHECK_ENABLED")):
        raise IsolationError("all candidate channel and health routes must be explicitly enabled")
    for key in ("HEALTHCHECK_HOST", "MESSENGER_WEBHOOK_HOST"):
        if stage.get(key) != "127.0.0.1":
            raise IsolationError(f"{key} must use a separate loopback listener")
    candidate_ports = {_port(stage, "HEALTHCHECK_PORT"), _port(stage, "MESSENGER_WEBHOOK_PORT")}
    prod_ports = {_port(prod, "HEALTHCHECK_PORT", "8082"), _port(prod, "MESSENGER_WEBHOOK_PORT", prod.get("WEBHOOK_PORT", "8081"))}
    if exclusive_reuse:
        if (len(candidate_ports) != 2
                or _port(stage, "MESSENGER_WEBHOOK_PORT") != _port(prod, "MESSENGER_WEBHOOK_PORT", prod.get("WEBHOOK_PORT", "8081"))
                or _port(stage, "HEALTHCHECK_PORT") in prod_ports):
            raise IsolationError("exclusive candidate must reuse only the old callback port, not the health port")
    elif len(candidate_ports) != 2 or candidate_ports & prod_ports:
        raise IsolationError("candidate listeners overlap production")
    try:
        stage_url = urlsplit(_required(stage, "MESSENGER_PUBLIC_BASE_URL"))
        prod_url = urlsplit(_required(prod, "MESSENGER_PUBLIC_BASE_URL"))
    except ValueError as exc:
        raise IsolationError("invalid messenger callback base URL") from exc
    if (stage_url.scheme != "https" or not stage_url.hostname or stage_url.username or stage_url.password
            or stage_url.query or stage_url.fragment or not prod_url.hostname):
        raise IsolationError("candidate callback base must be an explicit HTTPS URL")
    if exclusive_reuse:
        if stage_url != prod_url:
            raise IsolationError("exclusive candidate must preserve the designated callback base")
    elif stage_url.hostname == prod_url.hostname:
        raise IsolationError("candidate callbacks require a distinct HTTPS test hostname")
    disabled = ["PAYMENT_HTTP_ENABLED", "TELEGRAM_STARS_ENABLED", "AI_ENABLED", "PREWARM_ENABLED"]
    if exclusive_reuse:
        disabled.extend(("PRIVACY_EXPORT_HTTP_ENABLED", "GROWTH_AD_EXECUTION_ENABLED", "SOVEREIGN_ENABLED",
                         "TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED"))
    for key in disabled:
        if stage.get(key) != "0":
            raise IsolationError(f"{key} must explicitly be 0 in candidate")
    # Do not provision commercial provider credentials in this free-journey target.
    for key, value in stage.items():
        if value and (key in {"PAY_PROVIDER_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"} or
                      (key.startswith(("YOOKASSA_", "YANDEX_DIRECT_", "GROWTH_YANDEX_", "VK_ADS_")) and any(part in key for part in ("TOKEN", "SECRET", "SHOP_ID", "API_KEY")))):
            raise IsolationError(f"commercial credential {key} is not permitted in candidate")
    try:
        actors = json.loads(_required(stage, "METRO_CANDIDATE_PROOF_ACTORS"))
    except (ValueError, TypeError) as exc:
        raise IsolationError("invalid candidate actor mapping") from exc
    if not isinstance(actors, dict) or set(actors) != {"telegram", "vk", "max"}:
        raise IsolationError("explicit actors required for all three candidate chats")
    for values in actors.values():
        if not isinstance(values, list) or not values or not all(isinstance(actor, str) and re.fullmatch(r"[1-9][0-9]{0,19}", actor) for actor in values):
            raise IsolationError("candidate actors must be explicit provider identities")
        if exclusive_reuse and len(values) != 1:
            raise IsolationError("exclusive candidate requires one explicit actor per channel")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--production-pid", type=int, required=True)
    parser.add_argument("--candidate-env", type=Path, required=True)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--exclusive-reuse", action="store_true", help="configuration check only; separate maintenance lease required")
    parser.add_argument("--owner-vk-replay-approval", type=Path, help="same exact root-approved historical records as preparation")
    args = parser.parse_args()
    try:
        if args.owner_vk_replay_approval and not args.exclusive_reuse:
            raise IsolationError("owner VK replay approval is restricted to exclusive candidate preparation")
        stage = _parse_candidate(args.candidate_env)
        prod = _process_environment(args.production_pid)
        validate_isolation(stage, prod, args.candidate_root, exclusive_reuse=args.exclusive_reuse)
        if args.exclusive_reuse:
            # Preparation may precede launch by hours. Re-read the same
            # authoritative identity and activity scope immediately before the
            # operator stops production, not just the saved environment.
            from scripts.prepare_exclusive_candidate import read_designated_actor, read_owner_vk_replay

            try:
                approval = (read_owner_vk_replay(args.owner_vk_replay_approval, root=args.candidate_root,
                                                 production_pid=args.production_pid) if args.owner_vk_replay_approval else None)
                current_actors = read_designated_actor(prod, approval) if approval else read_designated_actor(prod)
            except IsolationError:
                raise
            except Exception as exc:  # validator: allow-wide-except
                raise IsolationError("cannot revalidate exclusive candidate activity scope") from exc
            if json.loads(stage["METRO_CANDIDATE_PROOF_ACTORS"]) != current_actors:
                raise IsolationError("exclusive candidate actor mapping has changed since preparation")
    except IsolationError as exc:
        print(f"CANDIDATE_CONFIGURATION_BLOCKED: {exc}")
        return 2
    except (OSError, UnicodeError, ValueError):
        print("CANDIDATE_CONFIGURATION_BLOCKED: cannot read or validate candidate/production configuration")
        return 2
    if args.exclusive_reuse:
        print("EXCLUSIVE_CANDIDATE_CONFIGURATION_OK (original service must stop; exact release lease required)")
    else:
        print("CANDIDATE_CONFIGURATION_ISOLATED (configuration only; not a deployed candidate or provider proof)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
