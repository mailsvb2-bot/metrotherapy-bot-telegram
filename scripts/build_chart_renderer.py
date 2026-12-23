"""Build the canonical local chart renderer; never build from a user request."""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess  # nosec B404 - fixed audited build command
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "native" / "chart_renderer"
TOOLCHAIN = "1.97.1"
RUSTUP_VERSION = "1.29.4"
AUDIT_VERSION = "0.23.0"
# Pinned official https://static.rust-lang.org/rustup/archive/1.29.4/... .sha256
RUSTUP_INSTALLERS = {
    "Linux": ("x86_64-unknown-linux-gnu/rustup-init", "dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13"),
    "Windows": ("x86_64-pc-windows-msvc/rustup-init.exe", "0dc87b5146cae6cc2f7dd73ba0c44d5937cdbb50b3937d6a5bb3b9a8f303876b"),
}
_MAX_INSTALLER = 64 * 1024 * 1024


def _version_matches(command: str, prefix: str, env: dict[str, str]) -> bool:
    try:
        version = subprocess.run([command, "--version"], check=True, capture_output=True, text=True, timeout=30, env=env)  # nosec B603
    except (OSError, subprocess.SubprocessError):
        return False
    return version.stdout.startswith(f"{prefix} {TOOLCHAIN} ")


def _bootstrap(work: Path, env: dict[str, str]) -> tuple[str, dict[str, str]]:
    if platform.machine().casefold() not in {"x86_64", "amd64"} or platform.system() not in RUSTUP_INSTALLERS:
        raise RuntimeError("chart_unsupported_toolchain_host")
    relative, expected = RUSTUP_INSTALLERS[platform.system()]
    url = f"https://static.rust-lang.org/rustup/archive/{RUSTUP_VERSION}/{relative}"
    with urllib.request.urlopen(url, timeout=90) as response:  # nosec B310 - fixed HTTPS release URL and pinned digest
        content = response.read(_MAX_INSTALLER+1)
    if len(content)>_MAX_INSTALLER or hashlib.sha256(content).hexdigest()!=expected:
        raise RuntimeError("chart_toolchain_installer_integrity")
    installer = work / Path(relative).name
    installer.write_bytes(content)
    installer.chmod(0o755)
    cargo_home, rustup_home = work / "cargo", work / "rustup"
    new_env = {**env, "CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(rustup_home)}
    new_env["PATH"] = str(cargo_home/"bin")+os.pathsep+env.get("PATH","")
    subprocess.run(  # nosec B603 - verified official installer, isolated directories only
        [str(installer), "-y", "--no-modify-path", "--profile", "minimal", "--default-toolchain", TOOLCHAIN],
        env=new_env, check=True, timeout=600,
    )
    cargo = cargo_home/"bin"/("cargo.exe" if os.name=="nt" else "cargo")
    rustc = cargo_home/"bin"/("rustc.exe" if os.name=="nt" else "rustc")
    if not _version_matches(str(cargo), "cargo", new_env) or not _version_matches(str(rustc), "rustc", new_env):
        raise RuntimeError("chart_toolchain_version")
    return str(cargo), new_env


def _toolchain(work: Path, allow_bootstrap: bool) -> tuple[str, dict[str, str]]:
    env = dict(os.environ)
    cargo, rustc = shutil.which("cargo"), shutil.which("rustc")
    if cargo and rustc and _version_matches(cargo, "cargo", env) and _version_matches(rustc, "rustc", env):
        return cargo, env
    if not allow_bootstrap:
        raise RuntimeError("chart_toolchain_unavailable")
    return _bootstrap(work, env)


def _verify_fonts() -> None:
    expected_files = {"DejaVuSans.ttf", "DejaVuSans-Bold.ttf"}
    seen = set()
    for line in (NATIVE / "fonts" / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split()
        if name not in expected_files or name in seen or hashlib.sha256((NATIVE/"fonts"/name).read_bytes()).hexdigest()!=digest:
            raise RuntimeError("chart_font_integrity")
        seen.add(name)
    if seen != expected_files:
        raise RuntimeError("chart_font_manifest_incomplete")


def _audit_lock(cargo: str, work: Path, env: dict[str, str]) -> None:
    """Release gate: audit the exact checked-in dependency lock, never bypass findings."""
    # Audit is a release prerequisite, not a retained build artifact. Its
    # compiler products must be gone before the renderer compilation begins.
    with tempfile.TemporaryDirectory(prefix="rustsec-", dir=work) as audit_dir:
        audit_work = Path(audit_dir)
        tools = audit_work / "tools"
        # Cargo installs the executable under tools/bin. Compiler products
        # are not needed to execute it; release scarce disk before fetching
        # the RustSec advisory database (not after that fetch has failed).
        with tempfile.TemporaryDirectory(prefix="compile-", dir=audit_work) as build_dir:
            install_env = {**env, "CARGO_TARGET_DIR": build_dir}
            subprocess.run(  # nosec B603 - pinned RustSec tool, confined to disposable build directory
                [cargo, "install", "cargo-audit", "--version", AUDIT_VERSION, "--locked",
                 "--no-default-features", "--root", str(tools)],
                env=install_env, cwd=audit_work, check=True, timeout=1200,
            )
        audit = tools / "bin" / ("cargo-audit.exe" if os.name == "nt" else "cargo-audit")
        subprocess.run(  # nosec B603 - exact checked-in lock; no advisory exemptions
            [str(audit), "audit", "--file", str(NATIVE / "Cargo.lock")],
            env=env, cwd=audit_work, check=True, timeout=300,
        )
    print("CHART_RUST_AUDIT_OK")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", action="store_true", help="Build-only: install verified toolchain in temporary directory if needed")
    parser.add_argument("--audit", action="store_true", help="Release gate: audit Rust dependencies against RustSec")
    args = parser.parse_args(argv)
    try:
        _verify_fonts()
        name = "metro-chart-renderer.exe" if os.name == "nt" else "metro-chart-renderer"
        with tempfile.TemporaryDirectory(prefix="metro-chart-build-") as directory:
            work = Path(directory)
            cargo, env = _toolchain(work, args.bootstrap)
            if args.audit:
                _audit_lock(cargo, work, env)
            target = work/"target"
            subprocess.run(  # nosec B603 - fixed Cargo build with exact lock
                [cargo, "build", "--release", "--locked", "--manifest-path", str(NATIVE/"Cargo.toml"), "--target-dir", str(target)],
                check=True, timeout=600, env=env,
            )
            # Test the deployed optimized profile with the same dependency
            # products, instead of building a second full debug dependency
            # tree on the persistent runner. Every Rust test still executes.
            subprocess.run(  # nosec B603 - exact same locked source, profile and compiler
                [cargo, "test", "--release", "--locked", "--manifest-path", str(NATIVE/"Cargo.toml"), "--target-dir", str(target)],
                check=True, timeout=600, env=env,
            )
            output = NATIVE/"bin"/name
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(prefix=".renderer-", dir=output.parent, delete=False) as handle:
                staged = Path(handle.name)
            try:
                shutil.copy2(target/"release"/name, staged)
                staged.chmod(0o755)
                os.replace(staged, output)
            finally:
                staged.unlink(missing_ok=True)
        sys.path.insert(0, str(ROOT))
        from services.chart_renderer import check_renderer

        check_renderer()
        print("CHART_RENDERER_BUILD_OK")
        return 0
    except RuntimeError as exc:
        # Fixed reasons from our own guardrails are safe. Do not copy compiler
        # environment or remote content into the deployment worker status.
        reason = str(exc) if str(exc).startswith("chart_") else type(exc).__name__
        print(f"CHART_BUILD_FAILED {reason}", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"CHART_BUILD_FAILED {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
