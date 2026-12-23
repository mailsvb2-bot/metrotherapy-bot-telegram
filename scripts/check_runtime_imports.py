"""Prove the installed production-only dependency set can import the real entrypoint.

The probe uses a fresh process, an allowlisted synthetic environment and an
isolated writable directory. It never starts the application or its providers.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
_IMPORT_MAIN = """
import sys
def deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
                 "socket.gethostbyaddr", "socket.sendto"}:
        raise RuntimeError("runtime import attempted network access")
sys.addaudithook(deny_network)
sys.path.insert(0, sys.argv[1])
import main
assert callable(main.create_application), "canonical application entrypoint missing"
"""


def check_runtime_imports(root: Path, *, executable: str = sys.executable) -> None:
    with tempfile.TemporaryDirectory(prefix="metro-runtime-import-") as directory:
        state = Path(directory)
        env = {
            "PATH": os.defpath,
            "HOME": str(state),
            "TMPDIR": str(state),
            "APP_ENV": "test",
            "LOAD_DOTENV": "0",
            "METRO_DB_ENGINE": "sqlite",
            "METRO_DB_PATH": str(state / "runtime.db"),
            "METRO_WRITABLE_ROOT": str(state),
            "METRO_DATA_DIR": str(state / "data"),
            "METRO_LOGS_DIR": str(state / "logs"),
            "LOG_FILE_DISABLED": "1",
            "AI_ENABLED": "0",
            "PAYMENT_HTTP_ENABLED": "0",
            "TELEGRAM_STARS_ENABLED": "0",
            "PREWARM_ENABLED": "0",
        }
        subprocess.run(
            [executable, "-I", "-B", "-c", _IMPORT_MAIN, str(root.resolve())],
            cwd=state,
            env=env,
            check=True,
            timeout=60,
        )


if __name__ == "__main__":
    check_runtime_imports(ROOT)
    print("RUNTIME_ENTRYPOINT_IMPORT_OK")
