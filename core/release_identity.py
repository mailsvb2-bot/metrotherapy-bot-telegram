from __future__ import annotations

"""One immutable boot identity for health and authenticated candidate proof."""

import json
import re
from pathlib import Path

from core.runtime_paths import PROJECT_ROOT


def read_release_identity(root: Path) -> str | None:
    marker = root / '.release.json'
    if not re.fullmatch(r'[0-9a-f]{40}', root.name) or root.name == '0' * 40:
        return None
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        # The release manager creates a small, sealed marker. Never expose
        # its paths, digests or any other metadata in the HTTP response.
        with marker.open('rb') as handle:
            raw = handle.read(4097)
        if len(raw) > 4096:
            return None
        info = json.loads(raw)
    except (OSError, ValueError):
        return None
    return root.name if isinstance(info, dict) and info.get('sha') == root.name else None


# Resolve once from the loaded code, never from a mutable current symlink.
BOOTED_RELEASE_SHA = read_release_identity(PROJECT_ROOT)
