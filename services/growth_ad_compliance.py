"""Fail-closed advertising jurisdiction admission, independent of spend approval.

Only an operator-reviewed, deployment-controlled policy may authorize a scope.
Caller-supplied ``policy_verified`` flags and provider credentials are not proof.
No legal conclusion is inferred from configuration, country or IP address.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
import json
import os
import re
from typing import Any

from services.commercial_funnel_contract import AD_PROVIDERS, AD_PLACEMENTS


@dataclass(frozen=True)
class ComplianceDecision:
    allowed: bool
    reason: str
    policy_fingerprint: str = ""


_PROVIDERS = AD_PROVIDERS - {"organic", "referral", "unknown"}
_PLACEMENTS = AD_PLACEMENTS - {"unknown"}
_FIELDS = frozenset({"provider", "placement", "account", "advertiser_country", "target_country",
                     "policy_verified", "verified_on", "valid_until", "evidence_reference", "territory_scope_verified",
                     "allowed_region_ids"})


def evaluate_ad_compliance(provider: str, placement: str, target_country: str, policy_verified: bool, *,
                           advertiser_country: str = "", verified_on: str = "", valid_until: str = "",
                           as_of: date | None = None) -> ComplianceDecision:
    provider = str(provider).strip().lower()
    placement = str(placement).strip().lower()
    advertiser = str(advertiser_country).strip().upper()
    country = str(target_country).strip().upper()
    if (provider == "telegram_ads" or placement == "telegram") and "RU" in {advertiser, country}:
        return ComplianceDecision(False, "telegram_advertising_blocked_ru")
    if policy_verified is not True:
        return ComplianceDecision(False, "compliance_not_verified")
    if provider not in _PROVIDERS or placement not in _PLACEMENTS:
        return ComplianceDecision(False, "compliance_placement_unknown")
    if not all(re.fullmatch(r"[A-Z]{2}", c) and c not in {"ZZ", "XX"} for c in (advertiser, country)):
        return ComplianceDecision(False, "compliance_jurisdiction_missing")
    try:
        checked = date.fromisoformat(verified_on)
        until = date.fromisoformat(valid_until)
    except (TypeError, ValueError):
        return ComplianceDecision(False, "compliance_review_date_missing")
    today = as_of or datetime.now(timezone.utc).date()
    if not checked <= today <= until or (until - checked).days > 90:
        return ComplianceDecision(False, "compliance_policy_stale")
    return ComplianceDecision(True, "policy_check_passed")


def _configured_policy() -> list[dict[str, Any]] | None:
    raw = os.getenv("GROWTH_AD_COMPLIANCE_POLICY_JSON", "")
    if not raw or len(raw) > 32768:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list) or not 1 <= len(data) <= 64:
        return None
    if any(not isinstance(item, dict) or set(item) != _FIELDS for item in data):
        return None
    return data


def compliance_for_scope(*, provider: str, placement: str, account: str,
                         target_country: str = "", region_id: Any = None) -> ComplianceDecision:
    """Resolve exact, single reviewed scope; unknown or ambiguous scopes deny."""
    provider = str(provider or "").strip().lower()
    placement = str(placement or "").strip().lower()
    account = str(account or "").strip()
    country = str(target_country or "").strip().upper()
    if country == "RU" and (provider == "telegram_ads" or placement == "telegram"):
        return ComplianceDecision(False, "telegram_advertising_blocked_ru")
    entries = _configured_policy()
    if not entries or not account:
        return ComplianceDecision(False, "compliance_not_verified")
    matches = [item for item in entries if item["provider"] == provider and item["placement"] == placement
               and item["account"] == account and (not country or item["target_country"] == country)]
    if len(matches) != 1:
        return ComplianceDecision(False, "compliance_scope_missing_or_ambiguous")
    item = matches[0]
    result = evaluate_ad_compliance(provider, placement, item["target_country"], item["policy_verified"],
                                    advertiser_country=item["advertiser_country"], verified_on=item["verified_on"],
                                    valid_until=item["valid_until"])
    if not result.allowed:
        return result
    reference = item["evidence_reference"]
    regions = item["allowed_region_ids"]
    if (item["territory_scope_verified"] is not True or not isinstance(reference, str)
            or not reference.strip() or len(reference) > 512 or not isinstance(regions, list)
            or len(regions) > 256 or any(type(r) is not int or r <= 0 for r in regions)):
        return ComplianceDecision(False, "compliance_territory_not_verified")
    if region_id is not None and (type(region_id) is not int or region_id not in regions):
        return ComplianceDecision(False, "compliance_region_outside_verified_scope")
    # Fingerprint binds the actual vetted record to the two-step review. A
    # changed country/placement/date/evidence record requires fresh consent.
    normalized = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return ComplianceDecision(True, result.reason, hashlib.sha256(normalized.encode()).hexdigest())


def action_requires_compliance(action: str, payload: dict[str, Any]) -> bool:
    # Never block the emergency ability to *stop* exposure. A reduction is
    # allowed only if both actual positive before/after amounts prove a decrease.
    if action == "campaign_pause":
        return False
    if action == "budget_change":
        before, after = payload.get("previous_weekly_minor"), payload.get("weekly_budget_minor")
        if type(before) is int and type(after) is int and 0 < after < before:
            return False
    return True


def compliance_for_action(action: str, target_platform: str, payload: dict[str, Any]) -> ComplianceDecision:
    if not action_requires_compliance(action, payload):
        return ComplianceDecision(True, "safety_reduction")
    provider = str(target_platform or "").strip().lower()
    declared = str(payload.get("ad_provider") or provider).strip().lower()
    if declared != provider:
        return ComplianceDecision(False, "compliance_provider_mismatch")
    legacy_placement = payload.get("placement")
    placement = payload.get("ad_placement")
    if provider == "yandex_direct":
        # Existing Direct adapter already independently binds search vs network.
        expected = None if legacy_placement not in (None, "search", "network") else (
            "yandex_network" if legacy_placement == "network" else "yandex_search"
        )
        if placement and placement != expected:
            return ComplianceDecision(False, "compliance_placement_mismatch")
        placement = expected
    if not placement:
        return ComplianceDecision(False, "compliance_placement_unknown")
    return compliance_for_scope(provider=provider, placement=str(placement), account=str(payload.get("account") or ""),
                                target_country=str(payload.get("target_country") or ""), region_id=payload.get("region_id"))


def paid_visual_compliance(*, target_country: str = "") -> ComplianceDecision:
    """The current paid creative UI lacks a placement selector; require a single
    explicit deployment scope instead of assuming generation provider == ad provider.
    Generation for another market/placement cannot reuse this scope.
    """
    country = os.getenv("GROWTH_VISUAL_AD_TARGET_COUNTRY", "").strip().upper()
    requested = str(target_country or "").strip().upper()
    if not country or requested and requested != country:
        return ComplianceDecision(False, "visual_compliance_target_missing_or_mismatch")
    return compliance_for_scope(provider=os.getenv("GROWTH_VISUAL_AD_PROVIDER", ""),
                                placement=os.getenv("GROWTH_VISUAL_AD_PLACEMENT", ""),
                                account=os.getenv("GROWTH_VISUAL_AD_ACCOUNT", ""), target_country=country)
