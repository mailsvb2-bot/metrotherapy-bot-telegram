from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
# Reviewed: operator backup script invokes pg_dump with a resolved local binary and no shell.
import subprocess  # nosec B404
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse


DEFAULT_ENV_FILE = Path("/etc/metrotherapy/metrotherapy.env")
DEFAULT_BACKUP_DIR = Path(os.getenv("METRO_POSTGRES_BACKUP_DIR", "/var/backups/metrotherapy/postgres"))
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_BACKUP_SUFFIXES = (".dump", ".sql", ".sql.gz")


def _required_bin(name: str, *, env_name: str | None = None) -> str:
    raw = (os.getenv(env_name or "") or name).strip()
    resolved = shutil.which(raw) if raw else None
    if resolved:
        return resolved
    raise SystemExit(f"required executable not found: {raw or name}")


def _load_env_file(path: str | Path | None) -> dict[str, str]:
    if not path:
        return {}
    env_path = Path(path)
    if not env_path.exists():
        return {}
    loaded: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        try:
            parts = shlex.split(value, posix=True)
            loaded[key] = parts[0] if len(parts) == 1 else value
        except ValueError:
            loaded[key] = value.strip('"').strip("'")
    return loaded


def _apply_env(values: dict[str, str]) -> None:
    for key, value in values.items():
        os.environ.setdefault(str(key), str(value))


def _database_url() -> str:
    engine = (os.getenv("METRO_DB_ENGINE") or "").strip().lower()
    if engine != "postgres":
        raise SystemExit("METRO_DB_ENGINE=postgres is required for Postgres backup")
    value = os.getenv("DATABASE_URL") or os.getenv("METRO_DATABASE_URL") or ""
    if not value.strip():
        raise SystemExit("DATABASE_URL is required for Postgres backup")
    return value.strip()


def _db_name(url: str) -> str:
    parsed = urlparse(url)
    name = (parsed.path or "").strip("/") or "metrotherapy"
    safe = "".join(ch for ch in name if ch.isalnum() or ch in {"_", "-"})
    return safe or "metrotherapy"


def _safe_backup_dir(backup_dir: Path) -> Path:
    resolved = backup_dir.expanduser().resolve()
    root = PROJECT_ROOT.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        pass
    else:
        raise SystemExit("Postgres backup dir must not be inside the repository")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def create_backup(*, backup_dir: Path = DEFAULT_BACKUP_DIR, quiet: bool = False) -> Path:
    url = _database_url()
    backup_dir = _safe_backup_dir(backup_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    pg_dump = _required_bin("pg_dump", env_name="PG_DUMP_BIN")
    fd, filename = tempfile.mkstemp(prefix=f"{_db_name(url)}_{stamp}_", suffix=".partial", dir=backup_dir)
    os.close(fd)
    partial = Path(filename)
    out = partial.with_suffix(".dump")
    try:
        # Never expose an unfinished/overwritten dump as latest, even if a
        # scheduled backup overlaps the release-specific snapshot.
        proc = subprocess.run(  # nosec B603
            [
                pg_dump,
                "--format=custom",
                "--no-owner",
                "--no-privileges",
                "--exclude-table=public.*manual_backup*",
                "--exclude-table=public.*_backup_*",
                "--file",
                str(partial),
                url,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or str(proc.returncode)
            raise SystemExit("POSTGRES_BACKUP_FAILED " + detail)
        if partial.stat().st_size <= 0:
            raise SystemExit("POSTGRES_BACKUP_FAILED backup file is empty")
        partial.chmod(0o600)
        # Same-directory link is atomic and refuses to replace an older backup.
        os.link(partial, out)
    finally:
        partial.unlink(missing_ok=True)
    if not quiet:
        print(f"POSTGRES_BACKUP_OK path={out} bytes={out.stat().st_size}")
    return out


def _is_supported_backup(path: Path) -> bool:
    name = path.name.lower()
    return path.is_file() and any(name.endswith(suffix) for suffix in SUPPORTED_BACKUP_SUFFIXES)


def prune_backups(*, backup_dir: Path = DEFAULT_BACKUP_DIR, keep: int = 14) -> None:
    backup_dir = backup_dir.expanduser().resolve()
    if keep <= 0 or not backup_dir.exists():
        return
    files = sorted(
        (path for path in backup_dir.iterdir() if _is_supported_backup(path)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for item in files[keep:]:
        item.unlink(missing_ok=True)
        print(f"POSTGRES_BACKUP_PRUNED {item}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a pg_dump backup for Metrotherapy Postgres")
    parser.add_argument("--env-file", default=os.getenv("METROTHERAPY_ENV_FILE", str(DEFAULT_ENV_FILE)))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--keep", type=int, default=int(os.getenv("METRO_POSTGRES_BACKUP_KEEP", "3")))
    parser.add_argument("--json", action="store_true", help="Emit a single exact backup receipt (requires --keep 0)")
    args = parser.parse_args()
    if args.json and args.keep != 0:
        parser.error("--json requires --keep 0 to preserve existing backups")

    _apply_env(_load_env_file(args.env_file))
    backup = create_backup(backup_dir=Path(args.backup_dir), quiet=args.json)
    if args.json:
        print(json.dumps({"path": str(backup), "size_bytes": backup.stat().st_size}))
    prune_backups(backup_dir=Path(args.backup_dir), keep=args.keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
