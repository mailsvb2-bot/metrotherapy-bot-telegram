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
import fcntl
import json
from contextlib import contextmanager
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
from services.audio_anchor import parse_anchor

EXTS = {".mp3", ".opus", ".ogg", ".wav", ".m4a"}


def check_source(source: Path) -> None:
    for sub in ("demo", "full"):
        path = source / sub
        if not path.is_dir() or path.is_symlink():
            raise ValueError(f"missing or linked audio directory: {sub}")
    tracks = [p for p in (source / "full").iterdir() if p.is_file() and p.suffix.lower() in EXTS]
    numbers = []
    for path in tracks:
        anchor = parse_anchor(path.name)
        if anchor is None or not re.match(r"^\d+_", path.name):
            raise ValueError(f"full audio has invalid anchor (1..1000): {path.name}")
        numbers.append(anchor.anchor)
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


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _locked(state: Path):
    """Serialize staging, activation, rollback and crash recovery across processes."""
    releases = state_dirs(state)
    lock = state / ".publication.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _recover_locked(state, releases)
        yield releases
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _journal_write(state: Path, data: dict[str, str | None]) -> None:
    temp = state / f".journal.{os.getpid()}.tmp"
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, state / ".publication-journal.json")
        _fsync_dir(state)
    finally:
        temp.unlink(missing_ok=True)


def swap(link: Path, target: Path | None) -> None:
    temp = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    try:
        if target is None:
            if link.is_symlink():
                link.unlink()
        else:
            os.symlink(str(target), temp)
            os.replace(temp, link)
        _fsync_dir(link.parent)
    finally:
        temp.unlink(missing_ok=True)


def _recover_locked(state: Path, releases: Path) -> None:
    journal = state / ".publication-journal.json"
    if not journal.exists():
        return
    data = json.loads(journal.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"old", "previous", "target"}:
        raise ValueError("invalid audio transaction journal")
    paths = {}
    for key in ("old", "previous", "target"):
        sha = data[key]
        if sha is None:
            paths[key] = None
            continue
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("invalid journal asset digest")
        path = releases / sha
        validate_asset_dir(path, expected_sha256=sha)
        paths[key] = path
    current = linked(state / "current", releases)
    if current == paths["target"]:
        swap(state / "previous", paths["old"])
    elif current == paths["old"]:
        swap(state / "previous", paths["previous"])
    else:
        raise ValueError("audio publication interrupted with unexpected current pointer")
    journal.unlink()
    _fsync_dir(state)


def stage(source: Path, state: Path, group: str | None = None) -> Path:
    source = source.resolve(strict=True)
    check_source(source)
    with _locked(state) as releases:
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
                _fsync_dir(releases)
            return destination
        finally:
            if temp.exists():
                shutil.rmtree(temp)


def _activate_locked(state: Path, releases: Path, sha: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("expected full SHA-256 digest")
    candidate = releases / sha
    validate_asset_dir(candidate, expected_sha256=sha)
    old = linked(state / "current", releases)
    if old == candidate:
        return candidate
    previous = linked(state / "previous", releases)
    _journal_write(state, {
        "old": old.name if old else None,
        "previous": previous.name if previous else None,
        "target": candidate.name,
    })
    swap(state / "previous", old)
    swap(state / "current", candidate)
    (state / ".publication-journal.json").unlink()
    _fsync_dir(state)
    return candidate


def activate(state: Path, sha: str) -> Path:
    with _locked(state) as releases:
        return _activate_locked(state, releases, sha)


def rollback(state: Path) -> Path:
    with _locked(state) as releases:
        previous = linked(state / "previous", releases)
        if previous is None:
            raise ValueError("no previous audio release")
        return _activate_locked(state, releases, previous.name)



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
