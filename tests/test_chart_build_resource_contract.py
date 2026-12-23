from pathlib import Path
import subprocess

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


def test_audit_runs_before_build_with_disposable_owned_products(monkeypatch, tmp_path):
    native = tmp_path / "native"
    native.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    unrelated = work / "unrelated"
    unrelated.write_bytes(b"preserve")
    monkeypatch.setattr(builder, "NATIVE", native)
    paths = []
    targets = []

    def run(args, **kwargs):
        audit_dir = kwargs["cwd"]
        assert audit_dir.parent == work
        paths.append(audit_dir)
        if args[1] == "install":
            target = Path(kwargs["env"]["CARGO_TARGET_DIR"])
            assert target.parent == audit_dir
            assert builder.AUDIT_VERSION in args and "--locked" in args
            (target / "large-intermediate").write_bytes(b"cache")
            targets.append(target)
        else:
            assert args[1:] == ["audit", "--file", str(native / "Cargo.lock")]
            assert not targets[0].exists(), "compiler products must disappear before advisory fetch"
            assert "CARGO_TARGET_DIR" not in kwargs["env"]

    monkeypatch.setattr(builder.subprocess, "run", run)
    builder._audit_lock("cargo", work, {})
    assert len(paths) == 2 and paths[0] == paths[1]
    assert not paths[0].exists()
    assert unrelated.read_bytes() == b"preserve"
