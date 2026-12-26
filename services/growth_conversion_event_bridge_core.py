from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from core.time_utils import normalize_utc_iso

_EVENT_TO_CONVERSION = {
    "demo_ack": "demo_ack",
    "audio_listened": "demo_ack",
    "sub_menu_open": "tariff_open",
    "funnel_start_command": "bot_start",
    "payment_started": "payment_started",
}

# Campaign labels used for internal aggregate analysis. Neither event details,
# advertising click identifiers nor free-form start payloads belong in the outbox.
_LOCAL_ATTRIBUTION_KEYS = frozenset({
    "source", "campaign", "creative", "utm_source", "utm_campaign", "utm_creative", "utm_content", "measurement_scope", "measurement_receipt", "entry_kind",
})



def safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def parse_event_meta(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    text = str(value or "").strip()
    if not text or not text.startswith("{"):
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def trusted_start_attribution(meta: Any, *, source: Any, correlation_id: Any) -> dict[str, Any]:
    """Only the canonical one-shot receipt can mark local consent as verified."""
    data = parse_event_meta(meta)
    result = {key: value for key, value in data.items() if key in _LOCAL_ATTRIBUTION_KEYS}
    result.pop("measurement_receipt", None)
    if (source not in {"telegram", "vk", "max"} or result.get("measurement_scope") != "first_party_link_v2" or
        not re.fullmatch(r"growth-measurement:[a-f0-9]{64}", str(correlation_id or ""))):
        result.pop("measurement_scope", None)
        result.pop("entry_kind", None)
    else:
        result["measurement_receipt"] = str(correlation_id)
    return result


def canonical_evidence_time(value: Any) -> datetime | None:
    """Fixed-window outcomes require an actual, explicitly UTC timestamp."""
    try:
        result = datetime.fromisoformat(str(value or ""))
    except (TypeError, ValueError):
        return None
    return result if result.utcoffset() == timedelta(0) else None


def bounded_start_attribution(
    meta: Any, *, source: Any, correlation_id: Any, created_at: Any,
    platform: str, observed_at: Any, require_consent: bool = False,
    allow_same_second: bool = True,
) -> dict[str, Any]:
    """One acquisition scope and expiry policy across events and payment evidence.

    Event receipt order can establish precedence within one second. A timestamp-
    only checkout quote cannot, and uses the strict ordering option instead.
    """
    attribution = trusted_start_attribution(meta, source=source, correlation_id=correlation_id)
    if attribution.get("measurement_scope") != "first_party_link_v2":
        return {} if require_consent else attribution
    if source != platform:
        return {}
    try:
        age = datetime.fromisoformat(normalize_utc_iso(observed_at)) - datetime.fromisoformat(normalize_utc_iso(created_at))
    except (TypeError, ValueError):
        return {}
    if not timedelta(0) <= age <= timedelta(days=30) or (not allow_same_second and age == timedelta(0)):
        return {}
    return attribution


def supported_event_names() -> tuple[str, ...]:
    return tuple(sorted(_EVENT_TO_CONVERSION))


def map_event_to_conversion(
    event_row: dict[str, Any],
    *,
    attribution: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    event_id = safe_int(event_row.get("id"))
    name = str(event_row.get("name") or event_row.get("event") or "").strip().lower()
    conversion_type = _EVENT_TO_CONVERSION.get(name)
    if event_id <= 0 or conversion_type is None:
        return None
    source = str(event_row.get("source") or "").strip().lower()
    if name == "funnel_start_command":
        if safe_int(event_row.get("user_id")) <= 0 or not trusted_start_attribution(
            event_row.get("meta"), source=source, correlation_id=event_row.get("correlation_id"),
        ).get("measurement_receipt"):
            return None
        platform = source
    elif name == "payment_started":
        meta = parse_event_meta(event_row.get("meta"))
        if (safe_int(event_row.get("user_id")) <= 0 or source not in {"telegram", "vk", "max"}
                or meta.get("provider") not in {"yookassa", "telegram_stars"}
                or safe_int(meta.get("amount")) <= 0 or not meta.get("package_id")):
            return None
        platform = source
    elif name == "audio_listened":
        meta = parse_event_meta(event_row.get("meta"))
        if meta.get("sequence_key") != "demo" or meta.get("source") != "manual_confirmed":
            return None
        platform = source if source in {"telegram", "vk", "max"} else "unknown"
    elif name == "sub_menu_open":
        platform = source if source in {"telegram", "vk", "max"} else "unknown" if source else "telegram"
    else:
        # Legacy demo_ack originated exclusively in Telegram. A native event
        # carrying an explicit other-channel source cannot claim TG progress.
        if source not in {"", "telegram"}:
            return None
        platform = "telegram"

    return {
        "conversion_type": conversion_type,
        "source_platform": platform,
        "source_event": name,
        "external_event_id": f"events:{event_id}",
        "user_id": safe_int(event_row.get("user_id")),
        "amount_minor": 0,
        "currency": "RUB",
        "attribution": {key: value for key, value in (attribution or {}).items() if key in _LOCAL_ATTRIBUTION_KEYS},
        "payload": {
            "event_id": event_id,
            "event_created_at": str(event_row.get("created_at") or event_row.get("ts") or ""),
        },
        "target_provider": "none",
    }
