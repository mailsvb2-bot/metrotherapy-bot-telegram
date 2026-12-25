from __future__ import annotations

import json
from urllib.parse import parse_qs, unquote_plus

_ALLOWED_KEYS = {
    "utm_source",
    "source",
    "src",
    "utm_campaign",
    "campaign",
    "camp",
    "utm_creative",
    "creative",
    "utm_content",
    "content",
    "ad_spend",
    "adspend",
    "cost",
}

_KEY_ALIASES = {
    "source": "utm_source",
    "src": "utm_source",
    "campaign": "utm_campaign",
    "camp": "utm_campaign",
    "creative": "utm_creative",
    "content": "utm_content",
    "adspend": "ad_spend",
    "cost": "ad_spend",
}

_DIRECT_PAYLOAD_ATTRIBUTION = {
    # Public Tilda landing has historically used ?start=site. Keep that stable
    # entrypoint measurable without requiring a landing-page republish.
    "site": {
        "utm_source": "website",
        "utm_campaign": "landing",
        "utm_creative": "site",
    },
}


_TOKEN_PREFIXES = (
    ("utm_source_", "utm_source"),
    ("source_", "utm_source"),
    ("src_", "utm_source"),
    ("utm_campaign_", "utm_campaign"),
    ("campaign_", "utm_campaign"),
    ("camp_", "utm_campaign"),
    ("utm_creative_", "utm_creative"),
    ("creative_", "utm_creative"),
    ("utm_content_", "utm_content"),
    ("content_", "utm_content"),
    ("ad_spend_", "ad_spend"),
    ("adspend_", "ad_spend"),
    ("cost_", "ad_spend"),
)


def _clean(value: object, *, limit: int = 120) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = unquote_plus(text)
    text = " ".join(text.replace("\n", " ").replace("\r", " ").split())
    return text[:limit]


def _canonical_key(key: object) -> str:
    raw = str(key or "").strip().lower().replace("-", "_")
    if raw not in _ALLOWED_KEYS:
        return ""
    return _KEY_ALIASES.get(raw, raw)


def _from_query(payload: str) -> dict[str, str]:
    if "=" not in payload:
        return {}
    parsed = parse_qs(payload, keep_blank_values=False)
    out: dict[str, str] = {}
    for key, values in parsed.items():
        canonical = _canonical_key(key)
        if not canonical or not values:
            continue
        value = _clean(values[0])
        if value:
            out[canonical] = value
    return out


def _from_json(payload: str) -> dict[str, str]:
    if not payload.startswith("{"):
        return {}
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in parsed.items():
        canonical = _canonical_key(key)
        cleaned = _clean(value)
        if canonical and cleaned:
            out[canonical] = cleaned
    return out


def _from_tokens(payload: str) -> dict[str, str]:
    out: dict[str, str] = {}
    normalized = payload.replace("--", "__").replace("|", "__")
    for token in [part.strip() for part in normalized.split("__") if part.strip()]:
        lowered = token.lower().replace("-", "_")
        for prefix, key in _TOKEN_PREFIXES:
            if lowered.startswith(prefix):
                value = _clean(token[len(prefix):])
                if value:
                    out[key] = value
                break
    return out


def _from_direct_payload(payload: str) -> dict[str, str]:
    mapped = _DIRECT_PAYLOAD_ATTRIBUTION.get(str(payload or "").strip().lower())
    return dict(mapped) if mapped else {}


def _from_short_ad_link(payload: str) -> dict[str, str]:
    if not payload.startswith("ad_"):
        return {}
    try:
        from services.admin_ad_links import resolve_ad_link_payload
    except ImportError:
        return {}
    try:
        resolved = resolve_ad_link_payload(payload)
    except RuntimeError:
        return {}
    except OSError:
        return {}
    except TypeError:
        return {}
    except ValueError:
        return {}
    if not resolved:
        return {}
    out: dict[str, str] = {}
    for key, value in resolved.items():
        cleaned = _clean(value)
        if cleaned:
            out[str(key)] = cleaned
    return out


def start_attribution_meta(payload: str | None) -> dict[str, str]:
    """Parse historical attribution metadata; not proof of consent or source.

    Supported formats:
    - DB-backed short ad IDs: ad_123
    - query-like: utm_source=telegram_ads&utm_campaign=may&utm_creative=video1&ad_spend=340
    - JSON-like: {"utm_source":"telegram_ads","utm_campaign":"may"}
    - Telegram-safe tokens: src_telegram_ads__camp_may__creative_video1__cost_340rub
    """
    raw = _clean(payload or "", limit=512)
    meta: dict[str, str] = {}
    if not raw:
        return meta
    # Preserve the recognized compact public identifiers for legacy report
    # parsing. Unknown/raw query bodies may include credentials or click IDs.
    if raw == "site" or (raw.startswith("ad_") and raw[3:].isdigit()):
        meta["payload"] = raw

    for source in (
        _from_direct_payload(raw),
        _from_short_ad_link(raw),
        _from_json(raw),
        _from_query(raw),
        _from_tokens(raw),
    ):
        meta.update(source)

    # Normalize user-facing aliases for admin reports that already look for these fields.
    if "utm_source" in meta:
        meta["source"] = meta["utm_source"]
    if "utm_campaign" in meta:
        meta["campaign"] = meta["utm_campaign"]
    if "utm_creative" in meta:
        meta["creative"] = meta["utm_creative"]
    return meta


def unmeasured_start_meta(payload: str | None, *, platform: str) -> dict[str, object]:
    """Record only the entry surface, never self-asserted advertising metadata.

    A registered-link identifier alone is not consent. The ticket redeemer is
    the existing owner of first-party attribution; functional deep links
    continue to work without copying their raw tokens into the event ledger.
    """
    meta: dict[str, object] = {"platform": platform}
    if str(payload or "").strip():
        meta["measurement_declined"] = True
    return meta


def registered_acquisition_dimensions(meta: dict, *, actual_messenger: str,
                                       verified_plan_id: str | None = None) -> dict[str, str]:
    """Project verified receipt metadata into independent commercial dimensions.

    Call only after verifying the registered consent receipt. The destination
    comes from the actual route, never from ad placement or publisher labels.
    Plan selection from URL is not a purchase and is therefore ignored.
    Historical missing placement/IDs remain unknown rather than being inferred.
    """
    import re
    from services.commercial_funnel_contract import AD_PROVIDERS, AD_PLACEMENTS, DESTINATION_MESSENGERS

    def identifier(value: object) -> str:
        if type(value) not in {str, int}:
            return "unknown"
        token = str(value)
        return token if re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", token) else "unknown"

    provider = identifier(meta.get("ad_provider") or meta.get("source"))
    placement = identifier(meta.get("ad_placement") or meta.get("placement"))
    if meta.get("ad_placement") and meta.get("placement") and meta["ad_placement"] != meta["placement"]:
        placement = "unknown"
    destination = actual_messenger if actual_messenger in DESTINATION_MESSENGERS else "unknown"
    return {
        "ad_provider": provider if provider in AD_PROVIDERS else "unknown",
        "ad_placement": placement if placement in AD_PLACEMENTS else "unknown",
        "destination_messenger": destination,
        "campaign_id": identifier(meta.get("campaign_id")),
        "creative_id": identifier(meta.get("creative_id")),
        "plan_id": identifier(verified_plan_id),
    }
