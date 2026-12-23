"""Build the canonical local chart renderer; never build from a user request."""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import platform
import shutil
import stat
import subprocess  # nosec B404 - fixed audited build command
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "native" / "chart_renderer"
TOOLCHAIN = "1.97.1"
RUSTUP_VERSION = "1.29.4"
AUDIT_VERSION = "0.23.0"
# Official RustSec release assets, digests and sizes from GitHub release API.
# Never infer a checksum from downloaded bytes or compile the audit tool on
# the constrained release runner. This is the same pinned cargo-audit version.
AUDIT_ASSETS = {
    ("Linux", "x86_64"): ("x86_64-unknown-linux-musl", "tgz", 6481356, "4f01c74ed84b2dffd0b1d37012a62cdf2a92c96e25bdf8eec7fcc0d4d3eb7811"),
    ("Linux", "aarch64"): ("aarch64-unknown-linux-gnu", "tgz", 5867831, "00eff3158429b9629abe8748e971f29f99ee53d4cff54a25072cbb15167bdda8"),
    ("Linux", "armv7l"): ("armv7-unknown-linux-gnueabihf", "tgz", 5582137, "56d04288332b44d611118a844d220fef6dd835e50879f7c94d7e71142a472653"),
    ("Windows", "x86_64"): ("x86_64-pc-windows-msvc", "zip", 6158091, "aafeb61206730029601a72e669a12231f8674427e6248d02f6cb382cb36d56b4"),
    ("Darwin", "aarch64"): ("aarch64-apple-darwin", "tgz", 5758164, "84101204e5b8013c9a8d7251766aebdef3e7fa1a3ef040cde44d65b48b8c4056"),
    ("Darwin", "x86_64"): ("x86_64-apple-darwin", "tgz", 6220205, "845ec02452dd233c292be887700ac99a38a697299423081ee0d8ea1a0c961464"),
}
_MAX_AUDIT_BINARY = 32 * 1024 * 1024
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


def _install_verified_audit(work: Path) -> Path:
    machine = platform.machine().casefold()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    asset = AUDIT_ASSETS.get((platform.system(), machine))
    if asset is None:
        raise RuntimeError("chart_audit_unsupported_host")
    target, extension, size, expected = asset
    stem = f"cargo-audit-{target}-v{AUDIT_VERSION}"
    name = "cargo-audit.exe" if extension == "zip" else "cargo-audit"
    member_name = f"{stem}/{name}"
    url = f"https://github.com/RustSec/rustsec/releases/download/cargo-audit/v{AUDIT_VERSION}/{stem}.{extension}"
    with urllib.request.urlopen(url, timeout=90) as response:  # nosec B310 - pinned official HTTPS release and SHA-256
        archive_bytes = response.read(size + 1)
    if len(archive_bytes) != size or hashlib.sha256(archive_bytes).hexdigest() != expected:
        raise RuntimeError("chart_audit_asset_integrity")

    # Read the single expected regular binary, never extract arbitrary paths.
    try:
        if extension == "zip":
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                members = [entry for entry in archive.infolist() if entry.filename == member_name]
                if (len(members) != 1 or members[0].is_dir() or stat.S_ISLNK(members[0].external_attr >> 16)
                        or not 0 < members[0].file_size <= _MAX_AUDIT_BINARY):
                    raise RuntimeError("chart_audit_asset_member")
                with archive.open(members[0]) as source:
                    binary_bytes = source.read(_MAX_AUDIT_BINARY + 1)
        else:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
                members = [entry for entry in archive.getmembers() if entry.name == member_name]
                if len(members) != 1 or not members[0].isfile() or not 0 < members[0].size <= _MAX_AUDIT_BINARY:
                    raise RuntimeError("chart_audit_asset_member")
                source = archive.extractfile(members[0])
                if source is None:
                    raise RuntimeError("chart_audit_asset_member")
                with source:
                    binary_bytes = source.read(_MAX_AUDIT_BINARY + 1)
    except (tarfile.TarError, zipfile.BadZipFile) as exc:
        raise RuntimeError("chart_audit_asset_archive") from exc
    if not 0 < len(binary_bytes) <= _MAX_AUDIT_BINARY:
        raise RuntimeError("chart_audit_asset_member")
    binary = work / name
    binary.write_bytes(binary_bytes)
    binary.chmod(0o755)
    return binary


def _audit_lock(work: Path, env: dict[str, str]) -> None:
    """Audit the exact checked-in lock with a verified release binary and fresh advisory database."""
    with tempfile.TemporaryDirectory(prefix="rustsec-", dir=work) as audit_dir:
        audit_work = Path(audit_dir)
        audit = _install_verified_audit(audit_work)
        version = subprocess.run(  # nosec B603 - verified pinned executable
            [str(audit), "audit", "--version"], env=env, cwd=audit_work,
            check=True, timeout=30, capture_output=True, text=True,
        )
        if version.stdout.strip() not in {f"cargo-audit-audit {AUDIT_VERSION}", f"cargo-audit {AUDIT_VERSION}"}:
            raise RuntimeError("chart_audit_version")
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
                _audit_lock(work, env)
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
