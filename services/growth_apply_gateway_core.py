from __future__ import annotations

import hashlib
import json
import os
from enum import StrEnum
from dataclasses import dataclass
from typing import Any

GATEWAY_MODE = "approval_only"
DISPATCH_ALLOWED = False


class GrowthExecutionMode(StrEnum):
    OBSERVE = "observe"
    APPROVAL_REQUIRED = "approval_required"
    AUTONOMOUS = "autonomous"


def commercial_explicit_write_block() -> str | None:
    """The new policy only narrows existing explicit approval/rollout gates.

    Unset mode preserves the legacy gates. AUTONOMOUS never grants an
    approval; the existing two-person admission is still mandatory.
    """
    raw = os.getenv("GROWTH_EXECUTION_MODE", "").strip().lower()
    kill = os.getenv("GROWTH_GLOBAL_KILL_SWITCH", "").strip().lower()
    if kill and kill not in ("0", "false", "no", "off"):
        return "commercial_global_kill_switch"
    if raw and raw not in {mode.value for mode in GrowthExecutionMode}:
        return "commercial_execution_mode_invalid"
    if raw == GrowthExecutionMode.OBSERVE:
        return "commercial_observe_only"
    return None

_ALLOWED_ACTION_TYPES = frozenset({
    "budget_change",
    "campaign_create",
    "ad_draft_prepare",
    "campaign_launch",
    "campaign_pause",
    "campaign_resume",
    "creative_rotate",
    "creative_attach",
    "creative_upload_video",
    "metrika_goal_create",
})

_ALLOWED_STATUSES = frozenset({
    "pending_review",
    "approved",
    "rejected",
    "expired",
})

_RISK_ORDER = {"low": 1, "medium": 2, "high": 3, "critical": 4}


@dataclass(frozen=True)
class ApplyPolicy:
    max_abs_budget_delta_minor: int = 0
    max_budget_delta_pct: float = 0.0
    allow_pause_resume: bool = False
    allow_creative_rotate: bool = False
    require_distinct_approver: bool = True
    kill_switch_enabled: bool = True
    allow_campaign_create: bool = False
    allow_campaign_launch: bool = False
    allow_metrika_goal_create: bool = False
    allow_metrika_owner_approval: bool = False


def _clean(value: Any, *, limit: int = 160) -> str:
    text = " ".join(str(value or "").replace("\n", " ").replace("\r", " ").split())
    return text[:limit]


def safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def stable_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_action_type(value: Any) -> str:
    action_type = _clean(value, limit=64).lower().replace("-", "_").replace(" ", "_")
    if action_type not in _ALLOWED_ACTION_TYPES:
        raise ValueError(f"unsupported_apply_action:{action_type or 'empty'}")
    return action_type


def normalize_status(value: Any) -> str:
    status = _clean(value, limit=64).lower()
    if status not in _ALLOWED_STATUSES:
        raise ValueError(f"unsupported_apply_status:{status or 'empty'}")
    return status


def normalize_direct_targeting(value: Any) -> dict[str, Any]:
    """Persist only the bounded advertising proof shown in the existing approval."""
    if (not isinstance(value, dict) or set(value) != {"manual_state", "audience_targets", "autotargeting"}
            or value["manual_state"] not in ("ON", "OFF", "SUSPENDED")
            or value["audience_targets"] != "none_observed"):
        raise ValueError("invalid_direct_targeting")
    auto = value["autotargeting"]
    if not isinstance(auto, dict):
        raise ValueError("invalid_direct_targeting")
    state = auto.get("state")
    if state == "not_returned":
        if set(auto) != {"state"}:
            raise ValueError("invalid_direct_targeting")
        return {"manual_state": value["manual_state"], "audience_targets": "none_observed",
                "autotargeting": {"state": state}}
    if (state not in ("ON", "OFF", "SUSPENDED") or type(auto.get("id")) is not int
            or not 0 < auto["id"] < 10**18
            or set(auto) - {"id", "state", "settings", "search_bid_auto", "search_bid_minor"}):
        raise ValueError("invalid_direct_targeting")
    proof: dict[str, Any] = {"id": auto["id"], "state": state}
    if "settings" in auto:
        settings = auto["settings"]
        fields = {"Categories": ("Exact", "Narrow", "Alternative", "Accessory", "Broader"),
                  "BrandOptions": ("WithoutBrands", "WithAdvertiserBrand", "WithCompetitorsBrand")}
        if not isinstance(settings, dict) or set(settings) != set(fields):
            raise ValueError("invalid_direct_targeting")
        for key, names in fields.items():
            row = settings[key]
            if not isinstance(row, dict) or set(row) != set(names) or any(flag not in ("YES", "NO") for flag in row.values()):
                raise ValueError("invalid_direct_targeting")
        proof["settings"] = {key: {name: settings[key][name] for name in names} for key, names in fields.items()}
    if "search_bid_auto" in auto or "search_bid_minor" in auto:
        if (auto.get("search_bid_auto") not in ("YES", "NO") or type(auto.get("search_bid_minor")) is not int
                or not 0 < auto["search_bid_minor"] <= 10**12):
            raise ValueError("invalid_direct_targeting")
        proof.update(search_bid_auto=auto["search_bid_auto"], search_bid_minor=auto["search_bid_minor"])
    return {"manual_state": value["manual_state"], "audience_targets": "none_observed", "autotargeting": proof}


def normalize_payload(value: dict[str, Any] | None) -> dict[str, Any]:
    source = dict(value or {})
    fingerprint = source.pop("compliance_fingerprint", None)
    out: dict[str, Any] = {}
    for key, raw in source.items():
        clean_key = _clean(key, limit=64)
        if not clean_key:
            continue
        if clean_key == "targeting":
            out[clean_key] = normalize_direct_targeting(raw)
        elif clean_key in {"rendered_image", "rendered_video"}:
            # The existing approval record owns only a bounded copy of this
            # artifact's receipt. Do not stringify it or accept arbitrary objects.
            if not isinstance(raw, dict):
                raise ValueError(f"invalid_{clean_key}")
            limits = {"pack_id": 128, "format_id": 16, "mime_type": 40, "sha256": 64}
            image: dict[str, Any] = {}
            for field, max_len in limits.items():
                item = raw.get(field)
                if not isinstance(item, str) or not item or len(item) > max_len:
                    raise ValueError(f"invalid_{clean_key}")
                image[field] = item
            price = raw.get("price")
            if price is not None:
                if not isinstance(price, dict) or not isinstance(price.get("concept"), str) or not isinstance(price.get("body"), str):
                    raise ValueError(f"invalid_{clean_key}_price")
                if len(price["concept"]) > 1200 or len(price["body"]) > 500:
                    raise ValueError(f"invalid_{clean_key}_price")
                out[clean_key] = {**image, "price": {"concept": price["concept"], "body": price["body"]}}
            else:
                out[clean_key] = image
        elif isinstance(raw, bool):
            out[clean_key] = raw
        elif isinstance(raw, int):
            out[clean_key] = raw
        elif isinstance(raw, float):
            out[clean_key] = round(raw, 6)
        elif raw is not None:
            cleaned = _clean(raw, limit=320)
            if cleaned:
                out[clean_key] = cleaned
        if len(out) >= 32:
            break
    if isinstance(fingerprint, str) and len(fingerprint) == 64:
        out["compliance_fingerprint"] = fingerprint
    return out


def action_request_key(
    *,
    action_type: str,
    target_platform: Any,
    target_ref: Any,
    payload: dict[str, Any] | None,
) -> str:
    normalized_type = normalize_action_type(action_type)
    seed = {
        "action_type": normalized_type,
        "target_platform": _clean(target_platform, limit=64).lower(),
        "target_ref": _clean(target_ref, limit=192),
        "payload": normalize_payload(payload),
    }
    digest = hashlib.sha256(stable_json(seed).encode("utf-8")).hexdigest()[:32]
    return f"growth_apply:v1:{normalized_type}:{digest}"


def evaluate_apply_policy(
    *,
    action_type: str,
    payload: dict[str, Any] | None,
    requester_id: int,
    approver_id: int | None,
    policy: ApplyPolicy,
    target_platform: str | None = None,
    metrika_owner_verified: bool = False,
) -> dict[str, Any]:
    normalized_type = normalize_action_type(action_type)
    normalized_payload = normalize_payload(payload)
    violations: list[str] = []

    if policy.kill_switch_enabled:
        violations.append("global_kill_switch_enabled")

    same_reviewer = approver_id is not None and int(approver_id) == int(requester_id)
    metrika_owner_approval = False
    if normalized_type == "metrika_goal_create":
        from services.growth_goal_mapping import OWNER_CONFIRMABLE_SITE_GOALS, SITE_GOALS

        valid_goal = (set(normalized_payload) == {"intent", "counter_id", "goal_code", "risk"}
                      and normalized_payload.get("intent") == "metrika_site_goal_v1"
                      and type(normalized_payload.get("counter_id")) is int
                      and 0 < normalized_payload["counter_id"] < 10**18
                      and normalized_payload.get("goal_code") in SITE_GOALS
                      and normalized_payload.get("risk") == "high"
                      and target_platform in (None, "yandex_metrika"))
        metrika_owner_approval = bool(same_reviewer and int(requester_id) > 0 and valid_goal
                                       and target_platform == "yandex_metrika"
                                       and normalized_payload.get("goal_code") in OWNER_CONFIRMABLE_SITE_GOALS
                                       and metrika_owner_verified is True and policy.allow_metrika_owner_approval)
        if not policy.allow_metrika_goal_create:
            violations.append("metrika_goal_creation_disabled")
        if same_reviewer and not metrika_owner_approval:
            violations.append("requester_cannot_self_approve")
        if not valid_goal:
            violations.append("metrika_goal_intent_invalid")
        if commercial_explicit_write_block():
            violations.append("commercial_write_disabled")
    elif normalized_type == "budget_change":
        delta_minor = abs(safe_int(normalized_payload.get("delta_minor")))
        delta_pct = abs(safe_float(normalized_payload.get("delta_pct")))
        if policy.max_abs_budget_delta_minor <= 0:
            violations.append("budget_changes_disabled")
        elif delta_minor > int(policy.max_abs_budget_delta_minor):
            violations.append("budget_delta_minor_exceeds_limit")
        if policy.max_budget_delta_pct <= 0:
            violations.append("budget_percent_changes_disabled")
        elif delta_pct > float(policy.max_budget_delta_pct):
            violations.append("budget_delta_pct_exceeds_limit")
    elif normalized_type in {"campaign_pause", "campaign_resume"} and not policy.allow_pause_resume:
        violations.append("pause_resume_disabled")
    elif normalized_type == "campaign_launch" and not policy.allow_campaign_launch:
        violations.append("campaign_launch_disabled")
    elif normalized_type in {"campaign_create", "ad_draft_prepare"} and not policy.allow_campaign_create:
        violations.append("campaign_create_disabled")
    elif normalized_type in {"creative_rotate", "creative_attach", "creative_upload_video"} and not policy.allow_creative_rotate:
        violations.append("creative_rotate_disabled")

    if normalized_type != "metrika_goal_create" and policy.require_distinct_approver and same_reviewer:
        violations.insert(1 if policy.kill_switch_enabled else 0, "requester_cannot_self_approve")

    compliance = None
    if target_platform is not None and normalized_type != "metrika_goal_create":
        from services.growth_ad_compliance import compliance_for_action

        compliance = compliance_for_action(normalized_type, target_platform, normalized_payload)
        if not compliance.allowed:
            violations.append(compliance.reason)
        elif compliance.policy_fingerprint != normalized_payload.get("compliance_fingerprint", ""):
            violations.append("compliance_policy_changed_or_unbound")

    risk = _clean(normalized_payload.get("risk"), limit=16).lower() or "high"
    if risk not in _RISK_ORDER:
        risk = "high"
    if _RISK_ORDER[risk] >= _RISK_ORDER["critical"]:
        violations.append("critical_risk_not_approvable")

    return {
        "action_type": normalized_type,
        "mode": GATEWAY_MODE,
        "dispatch_allowed": DISPATCH_ALLOWED,
        "policy_passed": not violations,
        "violations": violations,
        "risk": risk,
        "compliance_reason": compliance.reason if compliance is not None else "not_a_provider_write",
        "payload": normalized_payload,
        **({"metrika_owner_approval": True} if metrika_owner_approval else {}),
    }


def next_status(*, current_status: str, decision: str, policy_passed: bool) -> str:
    current = normalize_status(current_status)
    normalized_decision = _clean(decision, limit=32).lower()
    if current != "pending_review":
        raise ValueError(f"apply_request_not_pending:{current}")
    if normalized_decision == "reject":
        return "rejected"
    if normalized_decision != "approve":
        raise ValueError(f"unsupported_apply_decision:{normalized_decision or 'empty'}")
    if not policy_passed:
        raise ValueError("apply_policy_blocked")
    return "approved"
