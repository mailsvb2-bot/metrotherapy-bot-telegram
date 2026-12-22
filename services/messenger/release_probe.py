from __future__ import annotations

"""Read-only, opt-in proof from isolated candidate test accounts.

A health check alone cannot show whether a particular bot chat reaches the
same release. A fresh client nonce must traverse the actual messenger ingress
and reply pipeline. This diagnostic is deliberately unavailable in production.
"""

import json
import os
import re

from core.environment import normalize_app_env
from core.release_identity import BOOTED_RELEASE_SHA


_PROBE = re.compile(r"release_probe_([0-9a-f]{24})")
_PLATFORMS = frozenset({"telegram", "vk", "max"})


def candidate_probe_payload(text: str | None) -> str:
    raw = str(text or "").strip().split(maxsplit=1)
    if len(raw) == 2 and raw[0].casefold() in {"/start", "start"}:
        return raw[1]
    return ""


def candidate_probe_response(payload: str, *, platform: str, external_user_id: str | int | None) -> str | None:
    match = _PROBE.fullmatch(payload)
    if match is None or normalize_app_env() != "stage" or os.getenv("METRO_CANDIDATE_PROOF_ENABLED") != "1":
        return None
    if platform not in _PLATFORMS or not BOOTED_RELEASE_SHA or external_user_id is None:
        return None
    # Use provider identities, not a linked internal account or caller-chosen
    # number. No wildcard, coercion of booleans or default actor is admitted.
    actor = str(external_user_id)
    if not re.fullmatch(r"[1-9][0-9]{0,19}", actor):
        return None
    try:
        configured = json.loads(os.getenv("METRO_CANDIDATE_PROOF_ACTORS", ""))
    except (ValueError, TypeError):
        return None
    allowed = configured.get(platform) if isinstance(configured, dict) else None
    if not isinstance(allowed, list) or not all(isinstance(item, str) and re.fullmatch(r"[1-9][0-9]{0,19}", item) for item in allowed):
        return None
    if actor not in allowed:
        return None
    return f"METRO_CANDIDATE_PROOF {match.group(1)} {BOOTED_RELEASE_SHA}"
