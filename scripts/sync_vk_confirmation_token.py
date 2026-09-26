from __future__ import annotations

"""Synchronize VK Callback API confirmation code into the production env file.

The command never prints the confirmation code or any other secret. It fetches
the current code with the configured community token, writes the env file
atomically, and keeps a timestamped backup beside the original file.
"""

import argparse
import os
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.vk_provider_audit import DEFAULT_API_VERSION, _api_call, _response_object

DEFAULT_ENV_FILE = Path("/etc/metrotherapy/metrotherapy.env")


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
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
            parsed = shlex.split(value, posix=True)
            values[key] = parsed[0] if len(parsed) == 1 else value.strip('"').strip("'")
        except ValueError:
            values[key] = value.strip('"').strip("'")
    return values


def _replace_env_assignment(text: str, key: str, value: str) -> tuple[str, bool]:
    lines = text.splitlines()
    result: list[str] = []
    replaced = False
    for raw in lines:
        stripped = raw.lstrip()
        prefix = ""
        candidate = stripped
        if stripped.startswith("export "):
            prefix = "export "
            candidate = stripped[len("export ") :]
        if candidate.startswith(key + "="):
            result.append(prefix + key + "=" + value)
            replaced = True
        else:
            result.append(raw)
    if not replaced:
        result.append(key + "=" + value)
    return "\n".join(result) + "\n", replaced


def sync_confirmation_token(env_file: Path) -> tuple[bool, Path]:
    env_file = env_file.expanduser().resolve()
    if not env_file.is_file():
        raise RuntimeError(f"env_file_missing:{env_file}")

    values = _load_env_file(env_file)
    token = values.get("VK_GROUP_TOKEN", "").strip()
    group_raw = values.get("VK_GROUP_ID", "").strip()
    api_version = values.get("VK_API_VERSION", "").strip() or DEFAULT_API_VERSION
    if not token or not group_raw:
        raise RuntimeError("vk_config_missing")
    try:
        group_id = int(group_raw)
    except ValueError as exc:
        raise RuntimeError("vk_group_id_invalid") from exc

    payload, code = _api_call(
        token,
        api_version,
        "groups.getCallbackConfirmationCode",
        {"group_id": group_id},
    )
    if code != 200:
        raise RuntimeError(f"vk_confirmation_api_failed:{code}")
    confirmation = str(_response_object(payload).get("code") or "").strip()
    if not confirmation:
        raise RuntimeError("vk_confirmation_empty")

    old_text = env_file.read_text(encoding="utf-8")
    old_value = values.get("VK_CONFIRMATION_TOKEN", "")
    if old_value == confirmation:
        return False, env_file

    new_text, _ = _replace_env_assignment(old_text, "VK_CONFIRMATION_TOKEN", confirmation)
    stat = env_file.stat()
    backup = env_file.with_name(
        env_file.name + ".bak-vk-confirmation-" + time.strftime("%Y%m%d%H%M%S")
    )
    shutil.copy2(env_file, backup)

    fd, tmp_name = tempfile.mkstemp(prefix="." + env_file.name + ".", dir=str(env_file.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tmp.write_text(new_text, encoding="utf-8")
        os.chmod(tmp, stat.st_mode & 0o777)
        os.chown(tmp, stat.st_uid, stat.st_gid)
        os.replace(tmp, env_file)
    finally:
        tmp.unlink(missing_ok=True)
    return True, backup


def main() -> int:
    parser = argparse.ArgumentParser(description="Synchronize VK callback confirmation code safely.")
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    args = parser.parse_args()

    try:
        changed, backup = sync_confirmation_token(Path(args.env_file))
    except OSError as exc:
        print(f"VK_CONFIRMATION_SYNC_FAILED reason={type(exc).__name__}:{exc}")
        return 1
    except RuntimeError as exc:
        print(f"VK_CONFIRMATION_SYNC_FAILED reason={type(exc).__name__}:{exc}")
        return 1
    except ValueError as exc:
        print(f"VK_CONFIRMATION_SYNC_FAILED reason={type(exc).__name__}:{exc}")
        return 1

    print(
        "VK_CONFIRMATION_SYNC_OK "
        f"changed={int(changed)} backup_created={int(changed)}"
        + (f" backup={backup}" if changed else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
