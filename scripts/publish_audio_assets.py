#!/usr/bin/env python3
"""Stage and atomically activate content-addressed audio independently of code.

Opt in via AUDIO_DIR=/var/lib/metrotherapy/audio-content/current/full and
DEMO_DIR=/var/lib/metrotherapy/audio-content/current/demo in the service env.
The immutable code release, its pinned audio, and the original uploads are untouched.
"""
from __future__ import annotations

import argparse
import os
import grp
import re
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from services.audio_asset_integrity import seal_asset_dir, validate_asset_dir

EXTS = {".mp3", ".opus", ".ogg", ".wav", ".m4a"}
NUMBER = re.compile(r"^(\d{1,4})(?=\D|$)")


def check_source(source: Path) -> None:
    for sub in ("demo", "full"):
        path = source / sub
        if not path.is_dir() or path.is_symlink():
            raise ValueError(f"missing or linked audio directory: {sub}")
    tracks = [p for p in (source / "full").iterdir() if p.is_file() and p.suffix.lower() in EXTS]
    numbers = []
    for path in tracks:
        match = NUMBER.match(path.name)
        if not match:
            raise ValueError(f"full audio missing numeric prefix: {path.name}")
        numbers.append(int(match.group(1)))
    if len(numbers) < 2 or not any(n % 2 for n in numbers) or not any(n % 2 == 0 for n in numbers):
        raise ValueError("full audio requires odd and even numbered tracks")
    duplicates = sorted(n for n, count in Counter(numbers).items() if count > 1)
    if duplicates:
        raise ValueError(f"duplicate full audio numbers: {duplicates}")
    for name in ("home", "work"):
        if not any(p.is_file() and p.stem.lower() == name and p.suffix.lower() in EXTS
                   for p in (source / "demo").iterdir()):
            raise ValueError(f"missing demo {name}")
    for path in source.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"unsupported source entry: {path}")
        if path.is_file() and path.suffix.lower() in EXTS and path.stat().st_size < 1024:
            raise ValueError(f"audio too small: {path}")


def state_dirs(state: Path) -> Path:
    if state.is_symlink():
        raise ValueError("state directory cannot be a symlink")
    state.mkdir(parents=True, exist_ok=True)
    releases = state / "releases"
    if releases.is_symlink():
        raise ValueError("releases directory cannot be a symlink")
    releases.mkdir(exist_ok=True)
    return releases


def linked(link: Path, releases: Path) -> Path | None:
    if not link.is_symlink():
        if link.exists():
            raise ValueError(f"refusing non-symlink pointer: {link}")
        return None
    target = (link.parent / os.readlink(link)).resolve(strict=True)
    if target.parent != releases.resolve():
        raise ValueError(f"pointer outside media store: {link}")
    validate_asset_dir(target)
    return target


def swap(link: Path, target: Path) -> None:
    temp = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    try:
        os.symlink(str(target), temp)
        os.replace(temp, link)
    finally:
        temp.unlink(missing_ok=True)


def stage(source: Path, state: Path, group: str | None = None) -> Path:
    source = source.resolve(strict=True)
    check_source(source)
    releases = state_dirs(state)
    temp = Path(tempfile.mkdtemp(prefix=".audio-build-", dir=releases))
    try:
        shutil.copytree(source, temp, symlinks=True, dirs_exist_ok=True)
        check_source(temp)
        for path in temp.rglob("*"):
            os.chmod(path, 0o750 if path.is_dir() else 0o640)
        os.chmod(temp, 0o750)
        info = seal_asset_dir(temp)
        if group is not None:
            gid = grp.getgrnam(group).gr_gid
            for path in temp.rglob("*"):
                os.chown(path, -1, gid, follow_symlinks=False)
            os.chown(temp, -1, gid)
        destination = releases / info.asset_sha256
        if destination.exists():
            validate_asset_dir(destination, expected_sha256=info.asset_sha256,
                               expected_file_count=info.file_count)
        else:
            os.rename(temp, destination)
        return destination
    finally:
        if temp.exists():
            shutil.rmtree(temp)


def activate(state: Path, sha: str) -> Path:
    releases = state_dirs(state)
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("expected full SHA-256 digest")
    candidate = releases / sha
    validate_asset_dir(candidate, expected_sha256=sha)
    old = linked(state / "current", releases)
    if old == candidate:
        return candidate
    if old is not None:
        linked(state / "previous", releases)
        swap(state / "previous", old)
    swap(state / "current", candidate)
    return candidate


def rollback(state: Path) -> Path:
    releases = state_dirs(state)
    previous = linked(state / "previous", releases)
    if previous is None:
        raise ValueError("no previous audio release")
    return activate(state, previous.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "activate", "rollback", "status"))
    parser.add_argument("--source", type=Path, default=Path("/root/metrotherapy/audio"))
    parser.add_argument("--state", type=Path, default=Path("/var/lib/metrotherapy/audio-content"))
    parser.add_argument("--sha", default="")
    parser.add_argument("--group", default="metrotherapy")
    args = parser.parse_args()
    if args.action == "stage":
        print("STAGED", stage(args.source, args.state, group=args.group))
    elif args.action == "activate":
        print("ACTIVE", activate(args.state, args.sha))
    elif args.action == "rollback":
        print("ROLLED_BACK", rollback(args.state))
    else:
        releases = state_dirs(args.state)
        for name in ("current", "previous"):
            print(name.upper(), linked(args.state / name, releases))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f"AUDIO_PUBLICATION_FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
