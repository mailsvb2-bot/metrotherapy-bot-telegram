from pathlib import Path
import hashlib
import io
import subprocess
import tarfile
import zipfile

import pytest

from scripts import build_chart_renderer as builder
from services import chart_renderer


def test_release_tests_share_build_profile_and_failed_test_does_not_replace_renderer(monkeypatch, tmp_path):
    native = tmp_path / "source"
    native.mkdir()
    name = "metro-chart-renderer.exe" if builder.os.name == "nt" else "metro-chart-renderer"
    output = native / "bin" / name
    output.parent.mkdir()
    output.write_bytes(b"old")
    monkeypatch.setattr(builder, "NATIVE", native)
    monkeypatch.setattr(builder, "_verify_fonts", lambda: None)
    monkeypatch.setattr(builder, "_toolchain", lambda *_: ("cargo", {}))
    checks = []
    calls = []
    monkeypatch.setattr(chart_renderer, "check_renderer", lambda: checks.append(output.read_bytes()))

    def run(args, **kwargs):
        calls.append(args)
        target = Path(args[args.index("--target-dir") + 1])
        assert "--release" in args and "--locked" in args
        if args[1] == "build":
            release = target / "release" / name
            release.parent.mkdir(parents=True)
            release.write_bytes(b"new")
        else:
            assert (target / "release" / name).read_bytes() == b"new"
            assert output.read_bytes() == b"old"
            if failing[0]:
                raise subprocess.CalledProcessError(1, args)

    failing = [True]
    monkeypatch.setattr(builder.subprocess, "run", run)
    assert builder.main([]) == 1
    assert output.read_bytes() == b"old"
    assert checks == []
    failing[0] = False
    assert builder.main([]) == 0
    assert output.read_bytes() == b"new"
    assert checks == [b"new"]
    assert [args[1] for args in calls] == ["build", "test", "build", "test"]


def _fake_official_archive(monkeypatch, system, *, bad_member=False, damaged=False):
    extension = "zip" if system == "Windows" else "tgz"
    target = "x86_64-pc-windows-msvc" if system == "Windows" else "x86_64-unknown-linux-musl"
    name = "cargo-audit.exe" if extension == "zip" else "cargo-audit"
    stem = f"cargo-audit-{target}-v{builder.AUDIT_VERSION}"
    member = f"{stem}/{name}"
    stream = io.BytesIO()
    payload = b"pinned-executable"
    if extension == "zip":
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(member if not bad_member else "../cargo-audit.exe", payload)
    else:
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            entry = tarfile.TarInfo(member)
            if bad_member:
                entry.type = tarfile.SYMTYPE
                entry.linkname = "/etc/passwd"
                archive.addfile(entry)
            else:
                entry.size = len(payload)
                archive.addfile(entry, io.BytesIO(payload))
    data = stream.getvalue()
    monkeypatch.setattr(builder.platform, "system", lambda: system)
    monkeypatch.setattr(builder.platform, "machine", lambda: "AMD64" if system == "Windows" else "x86_64")
    monkeypatch.setattr(builder, "AUDIT_ASSETS", {
        (system, "x86_64"): (target, extension, len(data), hashlib.sha256(data).hexdigest())
    })
    def urlopen(url, timeout):
        assert url == f"https://github.com/RustSec/rustsec/releases/download/cargo-audit/v{builder.AUDIT_VERSION}/{stem}.{extension}"
        assert timeout == 90
        return io.BytesIO((b"x" + data[1:]) if damaged else data)
    monkeypatch.setattr(builder.urllib.request, "urlopen", urlopen)
    return payload


@pytest.mark.parametrize("system", ["Linux", "Windows"])
def test_audit_uses_verified_release_and_exact_lock_without_compiler_products(monkeypatch, tmp_path, system):
    payload = _fake_official_archive(monkeypatch, system)
    native = tmp_path / "source"
    native.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    unrelated = work / "unrelated"
    unrelated.write_bytes(b"preserve")
    monkeypatch.setattr(builder, "NATIVE", native)
    paths = []
    calls = []

    def run(args, **kwargs):
        audit_dir = kwargs["cwd"]
        assert audit_dir.parent == work
        paths.append(audit_dir)
        calls.append(args[1:])
        assert Path(args[0]).read_bytes() == payload
        assert not list(audit_dir.glob("compile-*"))
        if args[-1] == "--version":
            return subprocess.CompletedProcess(args, 0, stdout=f"cargo-audit-audit {builder.AUDIT_VERSION}\n")
        assert args[1:] == ["audit", "--file", str(native / "Cargo.lock")]
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(builder.subprocess, "run", run)
    builder._audit_lock(work, {})
    assert calls == [["audit", "--version"], ["audit", "--file", str(native / "Cargo.lock")]]
    assert paths[0] == paths[1] and not paths[0].exists()
    assert unrelated.read_bytes() == b"preserve"


@pytest.mark.parametrize("system", ["Linux", "Windows"])
@pytest.mark.parametrize("bad_member,damaged", [(True, False), (False, True)])
def test_bad_archive_fails_before_executing_anything(monkeypatch, tmp_path, system, bad_member, damaged):
    _fake_official_archive(monkeypatch, system, bad_member=bad_member, damaged=damaged)
    monkeypatch.setattr(builder.subprocess, "run", lambda *_a, **_kw: pytest.fail("unverified executable ran"))
    with pytest.raises(RuntimeError, match="chart_audit_asset_(integrity|member)"):
        builder._audit_lock(tmp_path, {})
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mismatch", [True, False])
def test_wrong_audit_version_or_advisory_failure_blocks_chart_publication(monkeypatch, tmp_path, mismatch):
    _fake_official_archive(monkeypatch, "Linux")
    native = tmp_path / "source"
    output = native / "bin" / "metro-chart-renderer"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"old")
    monkeypatch.setattr(builder, "NATIVE", native)
    monkeypatch.setattr(builder, "_verify_fonts", lambda: None)
    monkeypatch.setattr(builder, "_toolchain", lambda *_: ("cargo", {}))
    calls = []
    def run(args, **kwargs):
        calls.append(args[1:])
        if args[-1] == "--version":
            return subprocess.CompletedProcess(args, 0, stdout="cargo-audit-audit 0.1.0" if mismatch else f"cargo-audit-audit {builder.AUDIT_VERSION}")
        if args[1] == "audit":
            raise subprocess.CalledProcessError(1, args)
        pytest.fail("chart build must not run after failed audit")
    monkeypatch.setattr(builder.subprocess, "run", run)
    assert builder.main(["--audit"]) == 1
    assert output.read_bytes() == b"old"
    assert len(calls) == (1 if mismatch else 2)
