from __future__ import annotations

import json
from hashlib import sha256
import logging
import re
import sqlite3
import os
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from services.db import db, tx
from services.growth_budget_reservations import (
    BudgetAdmissionBlocked, SpendEnvelope, account_digest, evidence_digest, global_budget_required, reserve_execution,
    unverified_provider_sources, current_budget_policy, assert_current_policy, record_weekly_observation, week_start, budget_credential_digest,
)
from services.growth_apply_gateway_core import (
    ApplyPolicy,
    GATEWAY_MODE,
    action_request_key,
    commercial_explicit_write_block,
    evaluate_apply_policy,
    next_status,
    normalize_action_type,
    normalize_payload,
    stable_json,
)
from services.migrations._helpers import table_exists

log = logging.getLogger(__name__)


class GrowthApplyGatewayUnavailable(RuntimeError):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, str(default)) or str(default))
    except (TypeError, ValueError):
        log.warning("Invalid integer Growth apply setting: %s", name)
        return default


def _env_float(name: str, default: float = 0.0) -> float:
    try:
        return float(os.getenv(name, str(default)) or str(default))
    except (TypeError, ValueError):
        log.warning("Invalid float Growth apply setting: %s", name)
        return default


def current_apply_policy() -> ApplyPolicy:
    return ApplyPolicy(
        max_abs_budget_delta_minor=max(0, _env_int("GROWTH_APPLY_MAX_BUDGET_DELTA_MINOR")),
        max_budget_delta_pct=max(0.0, _env_float("GROWTH_APPLY_MAX_BUDGET_DELTA_PCT")),
        allow_pause_resume=_env_bool("GROWTH_APPLY_ALLOW_PAUSE_RESUME", False),
        allow_campaign_launch=_env_bool("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", False),
        allow_campaign_create=_env_bool("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", False),
        allow_metrika_goal_create=_env_bool("GROWTH_METRIKA_GOAL_WRITES_ENABLED", False),
        allow_metrika_owner_approval=_env_bool("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", False),
        allow_creative_rotate=_env_bool("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", False),
        require_distinct_approver=_env_bool("GROWTH_APPLY_REQUIRE_DISTINCT_APPROVER", True),
        kill_switch_enabled=_env_bool("GROWTH_APPLY_KILL_SWITCH", True),
    )


def metrika_owner_goal_approval_enabled(actor: int, *, policy: ApplyPolicy | None = None) -> bool:
    """Explicit, current immutable superadmin only; no staff or other action inherits this."""
    from services.admin import is_superadmin

    return bool(type(actor) is int and actor > 0 and (policy or current_apply_policy()).allow_metrika_owner_approval
                and is_superadmin(actor))


def metrika_owner_review_allowed(request: dict[str, Any], actor: int, *, policy: ApplyPolicy) -> bool:
    return bool(request.get("action_type") == "metrika_goal_create" and request.get("target_platform") == "yandex_metrika"
                and type(request.get("requested_by")) is int and request["requested_by"] == actor
                and metrika_owner_goal_approval_enabled(actor, policy=policy))


def ensure_schema(conn: Any) -> None:
    if not table_exists(conn, "growth_apply_requests"):
        raise GrowthApplyGatewayUnavailable("growth_apply_requests_schema_not_migrated")
    if not table_exists(conn, "growth_apply_audit"):
        raise GrowthApplyGatewayUnavailable("growth_apply_audit_schema_not_migrated")


def _rowdict(row: Any | None) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {str(key): row[key] for key in row.keys()}
    return {}


def _audit(
    conn: Any,
    *,
    request_id: int,
    event_type: str,
    actor_id: int,
    before_status: str | None,
    after_status: str | None,
    details: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO growth_apply_audit(
            request_id, event_type, actor_id, before_status, after_status,
            details_json, created_at
        ) VALUES(?,?,?,?,?,?,?)
        """.strip(),
        (
            int(request_id),
            str(event_type),
            int(actor_id),
            before_status,
            after_status,
            stable_json(normalize_payload(details)),
            _utc_now().isoformat(),
        ),
    )


def create_apply_request(
    *,
    action_type: str,
    target_platform: str,
    target_ref: str,
    payload: dict[str, Any] | None,
    requested_by: int,
    ttl_minutes: int = 60,
) -> dict[str, Any]:
    normalized_type = normalize_action_type(action_type)
    normalized_payload = normalize_payload(payload)
    # Bind the deployment-reviewed policy at the canonical request owner; never
    # trust a caller-provided fingerprint or country declaration as authority.
    if normalized_payload.get("intent") == "direct_campaign_weekly_v2":
        from services.growth_ad_compliance import compliance_for_action

        normalized_payload.pop("compliance_fingerprint", None)
        compliance = compliance_for_action(normalized_type, target_platform, normalized_payload)
        if compliance.allowed and compliance.policy_fingerprint:
            normalized_payload["compliance_fingerprint"] = compliance.policy_fingerprint
    policy = current_apply_policy()
    evaluation = evaluate_apply_policy(
        action_type=normalized_type,
        payload=normalized_payload,
        requester_id=int(requested_by),
        approver_id=None,
        policy=policy,
        target_platform=target_platform if normalized_payload.get("intent") in {"direct_campaign_weekly_v2", "metrika_site_goal_v1"} else None,
    )
    request_key = action_request_key(
        action_type=normalized_type,
        target_platform=target_platform,
        target_ref=target_ref,
        payload=normalized_payload,
    )
    now = _utc_now()
    ttl = max(5, min(int(ttl_minutes), 24 * 60))
    expires_at = now + timedelta(minutes=ttl)

    with db() as conn:
        ensure_schema(conn)
        with tx(conn):
            conn.execute(
                """
                INSERT OR IGNORE INTO growth_apply_requests(
                    request_key, action_type, target_platform, target_ref,
                    payload_json, policy_json, status, mode, dispatch_allowed,
                    requested_by, requested_at, expires_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """.strip(),
                (
                    request_key,
                    normalized_type,
                    str(target_platform or "none").strip().lower() or "none",
                    str(target_ref or "").strip(),
                    stable_json(normalized_payload),
                    stable_json({**asdict(policy), "evaluation": evaluation}),
                    "pending_review",
                    GATEWAY_MODE,
                    0,
                    int(requested_by),
                    now.isoformat(),
                    expires_at.isoformat(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM growth_apply_requests WHERE request_key=? LIMIT 1",
                (request_key,),
            ).fetchone()
            data = _rowdict(row)
            if not data:
                raise RuntimeError("growth_apply_request_insert_failed")
            request_id = int(data["id"])
            audit_count = conn.execute(
                "SELECT COUNT(*) AS n FROM growth_apply_audit WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if int(_rowdict(audit_count).get("n") or 0) == 0:
                _audit(
                    conn,
                    request_id=request_id,
                    event_type="request_created",
                    actor_id=int(requested_by),
                    before_status=None,
                    after_status="pending_review",
                    details={
                        "policy_passed": evaluation["policy_passed"],
                        "violations": ",".join(evaluation["violations"]),
                    },
                )
    return data


def safe_reduction_request_payload(request: dict[str, Any]) -> dict[str, Any]:
    """Only exact canonical Direct pause or strictly decreasing budget requests."""
    from services.growth_yandex_campaigns import CampaignBlocked

    action, ref = request.get("action_type"), request.get("target_ref")
    try:
        payload = json.loads(request["payload_json"])
    except (ValueError, KeyError, TypeError):
        raise CampaignBlocked("Не подтверждены данные заявки.") from None
    if (action not in {"campaign_pause", "budget_change"} or request.get("target_platform") != "yandex_direct"
            or not isinstance(ref, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", ref)
            or not isinstance(payload, dict) or payload.get("intent") != "direct_campaign_weekly_v2"
            or not isinstance(payload.get("account"), str) or not payload["account"]
            or type(request.get("requested_by")) is not int or request["requested_by"] <= 0
            or payload.get("risk") != "high" or not isinstance(payload.get("submission"), str)
            or not payload["submission"].startswith(f"{request['requested_by']}:")
            or request.get("request_key") != action_request_key(action_type=action, target_platform="yandex_direct",
                                                               target_ref=ref, payload=payload)):
        raise CampaignBlocked("Разрешена только точная заявка Директа на остановку или снижение.")
    if action == "budget_change":
        before, after = payload.get("previous_weekly_minor"), payload.get("weekly_budget_minor")
        if type(before) is not int or type(after) is not int or not 0 < after < before <= 10**12:
            raise CampaignBlocked("В этом контуре разрешено только снижение бюджета.")
    elif any(key in payload for key in ("previous_weekly_minor", "weekly_budget_minor", "delta_minor", "delta_pct")):
        raise CampaignBlocked("Заявка на остановку не должна менять бюджет.")
    return payload


def decide_apply_request(
    *,
    request_id: int,
    decision: str,
    decided_by: int,
    reason: str,
    confirmation_token_hash: str | None = None,
    native_request_digest: str | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    expired = False
    updated_data: dict[str, Any] = {}

    with db() as conn:
        ensure_schema(conn)
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM growth_apply_requests WHERE id=? LIMIT 1",
                (int(request_id),),
            ).fetchone()
            data = _rowdict(row)
            if not data:
                raise ValueError("growth_apply_request_not_found")

            current_status = str(data.get("status") or "")
            expires_at_raw = str(data.get("expires_at") or "")
            if expires_at_raw and datetime.fromisoformat(expires_at_raw) <= now:
                conn.execute(
                    """
                    UPDATE growth_apply_requests
                    SET status='expired', decided_by=?, decided_at=?, decision_reason=?
                    WHERE id=? AND status='pending_review'
                    """.strip(),
                    (int(decided_by), now.isoformat(), "ttl_expired", int(request_id)),
                )
                changed = conn.execute("SELECT changes() AS n").fetchone()
                if int(_rowdict(changed).get("n") or 0) != 1:
                    raise RuntimeError("growth_apply_request_concurrent_transition")
                _audit(
                    conn,
                    request_id=int(request_id),
                    event_type="request_expired",
                    actor_id=int(decided_by),
                    before_status=current_status,
                    after_status="expired",
                    details={"reason": "ttl_expired"},
                )
                updated = conn.execute(
                    "SELECT * FROM growth_apply_requests WHERE id=? LIMIT 1",
                    (int(request_id),),
                ).fetchone()
                updated_data = _rowdict(updated)
                expired = True
            else:
                payload = json.loads(str(data.get("payload_json") or "{}"))
                policy = current_apply_policy()
                owner_approval = decision == "approve" and metrika_owner_review_allowed(data, decided_by, policy=policy)
                if owner_approval:
                    ref = f"{payload.get('counter_id')}:{payload.get('goal_code')}" if isinstance(payload, dict) else ""
                    if (not ref or data.get("target_ref") != ref or data.get("request_key") != action_request_key(
                            action_type="metrika_goal_create", target_platform="yandex_metrika", target_ref=ref, payload=payload)):
                        raise ValueError("metrika_request_binding_invalid")
                    # Generic review calls cannot invent this exception. A consumed, unexpired
                    # one-time confirmation must be bound to the exact request and owner.
                    receipt = _rowdict(conn.execute(
                        "SELECT * FROM growth_apply_confirmations WHERE token_hash=?", (confirmation_token_hash or "",),
                    ).fetchone())
                    if (reason != "telegram_two_step_approve" or not receipt
                            or receipt.get("request_id") != request_id or receipt.get("admin_id") != decided_by
                            or receipt.get("decision") != "approve" or receipt.get("status") != "consumed"
                            or not receipt.get("consumed_at")
                            or not datetime.fromisoformat(receipt["created_at"]) <= datetime.fromisoformat(receipt["consumed_at"]) <= now < datetime.fromisoformat(receipt["expires_at"])):
                        raise ValueError("metrika_owner_confirmation_required")
                    reason = "telegram_metrika_owner_two_step_approve"
                elif reason == "telegram_metrika_owner_two_step_approve":
                    raise ValueError("metrika_owner_confirmation_required")
                elif reason in {"native_vk_two_step_approve", "native_max_two_step_approve", "native_telegram_two_step_approve"}:
                    from services.growth_apply_review import can_review_growth_apply

                    safe_reduction_request_payload(data)
                    require_campaign_operator(int(data["requested_by"]), str(data["action_type"]))
                    if (not can_review_growth_apply(decided_by) or int(data["requested_by"]) == decided_by
                            or sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest() != native_request_digest):
                        raise ValueError("native_reduction_request_changed")
                    receipt = _rowdict(conn.execute(
                        "SELECT * FROM growth_apply_confirmations WHERE token_hash=?", (confirmation_token_hash or "",),
                    ).fetchone())
                    if (decision != "approve" or not receipt or receipt.get("request_id") != request_id
                            or receipt.get("admin_id") != decided_by or receipt.get("decision") != "approve"
                            or receipt.get("status") != "consumed" or not receipt.get("consumed_at")
                            or not datetime.fromisoformat(receipt["created_at"]) <= datetime.fromisoformat(receipt["consumed_at"]) <= now < datetime.fromisoformat(receipt["expires_at"])):
                        raise ValueError("native_reduction_confirmation_required")
                evaluation = evaluate_apply_policy(
                    action_type=str(data.get("action_type") or ""),
                    payload=payload if isinstance(payload, dict) else {},
                    requester_id=int(data.get("requested_by") or 0),
                    approver_id=int(decided_by),
                    policy=policy,
                    target_platform=str(data.get("target_platform") or "") if isinstance(payload, dict) and payload.get("intent") in {"direct_campaign_weekly_v2", "metrika_site_goal_v1"} else None,
                    metrika_owner_verified=owner_approval,
                )
                target_status = next_status(
                    current_status=current_status,
                    decision=decision,
                    policy_passed=bool(evaluation["policy_passed"]),
                )
                conn.execute(
                    """
                    UPDATE growth_apply_requests
                    SET status=?, decided_by=?, decided_at=?, decision_reason=?,
                        policy_json=?, dispatch_allowed=0, mode=?
                    WHERE id=? AND status='pending_review'
                    """.strip(),
                    (
                        target_status,
                        int(decided_by),
                        now.isoformat(),
                        str(reason or "").strip()[:500],
                        stable_json({**asdict(policy), "evaluation": evaluation}),
                        GATEWAY_MODE,
                        int(request_id),
                    ),
                )
                changed = conn.execute("SELECT changes() AS n").fetchone()
                if int(_rowdict(changed).get("n") or 0) != 1:
                    raise RuntimeError("growth_apply_request_concurrent_transition")
                _audit(
                    conn,
                    request_id=int(request_id),
                    event_type=f"request_{target_status}",
                    actor_id=int(decided_by),
                    before_status=current_status,
                    after_status=target_status,
                    details={"reason": reason, "policy_passed": evaluation["policy_passed"],
                             **({"metrika_owner_approval": True} if owner_approval else {})},
                )
                updated = conn.execute(
                    "SELECT * FROM growth_apply_requests WHERE id=? LIMIT 1",
                    (int(request_id),),
                ).fetchone()
                updated_data = _rowdict(updated)

    if expired:
        raise ValueError("growth_apply_request_expired")
    return updated_data


def _created_draft_recovery_id(raw: str) -> int | None:
    try:
        observation = json.loads(raw)
    except (TypeError, ValueError):
        return None
    target = observation.get("created_campaign_id") if isinstance(observation, dict) else None
    return target if type(target) is int and 0 < target < 10**18 else None


def _draft_lookup_available(raw: str) -> bool:
    observation = json.loads(raw)
    flag = observation.get("draft_lookup") if isinstance(observation, dict) else None
    return type(flag) is int and flag == 1


def _prepared_ad_recovery_evidence(raw: str) -> dict[str, int]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        return {}
    keys = ["prepared_group_id", "prepared_keyword_id"]
    if "prepared_ad_id" in value:
        keys.append("prepared_ad_id")
    if any(type(value.get(key)) is not int or not 0 < value[key] < 10**18 for key in keys):
        return {}
    return {key: value[key] for key in keys}


def _attachment_recovery_evidence(raw: str) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        return {}
    if type(value.get("video_creative_id")) is int and value["video_creative_id"] > 0:
        return value
    if isinstance(value.get("image_hash"), str) and re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", value["image_hash"]):
        return value
    return {}


def _video_upload_identity(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if (not isinstance(value, dict) or type(value.get("campaign_id")) is not int
            or type(value.get("ad_id")) is not int or min(value["campaign_id"], value["ad_id"]) <= 0
            or not isinstance(value.get("creative_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", value["creative_sha256"])
            or not isinstance(value.get("video_id"), str) or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", value["video_id"])):
        return {}
    return value


def _upload_claim_can_recheck(status: str, claimed_at: str, evidence: object) -> bool:
    if not evidence:
        return False
    if status == "unknown":
        return True
    # A worker may crash after journaling the ID. Only a stale claimed upload
    # can be reconciled, by readback alone; no automatic replay is possible.
    try:
        return status == "claimed" and datetime.fromisoformat(claimed_at) <= _utc_now() - timedelta(minutes=5)
    except (TypeError, ValueError):
        return False


def apply_gateway_snapshot(*, limit: int = 20) -> dict[str, Any]:
    policy = current_apply_policy()
    with db() as conn:
        ensure_schema(conn)
        rows = conn.execute(
            """
            SELECT id, action_type, target_platform, target_ref, status, mode,
                   dispatch_allowed, requested_by, requested_at, decided_by,
                   decided_at, decision_reason, expires_at
            FROM growth_apply_requests
            ORDER BY id DESC
            LIMIT ?
            """.strip(),
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        counts = conn.execute(
            "SELECT status, COUNT(*) AS n FROM growth_apply_requests GROUP BY status"
        ).fetchall()
        latest = [_rowdict(row) for row in rows]
        execution_counts = None
        reconciliation = []
        if table_exists(conn, "growth_apply_executions"):
            # A bounded recent list is navigation, never global execution evidence.
            totals = conn.execute("SELECT status, COUNT(*) AS n FROM growth_apply_executions GROUP BY status").fetchall()
            execution_counts = {str(row["status"]): int(row["n"]) for row in totals}
            # Old unresolved requests remain discoverable even after new requests
            # displace them. Unknown outcomes precede in-flight claims.
            reconciliation = [_rowdict(row) for row in conn.execute(
                """SELECT r.id,r.action_type,r.target_platform,r.target_ref,r.status,r.mode,
                          r.dispatch_allowed,r.requested_by,r.requested_at,r.decided_by,
                          r.decided_at,r.decision_reason,r.expires_at
                   FROM growth_apply_requests r JOIN growth_apply_executions e ON r.id=e.request_id
                   WHERE e.status IN ('unknown','claimed')
                   ORDER BY CASE WHEN e.status='unknown' THEN 0 ELSE 1 END,r.id LIMIT 20"""
            ).fetchall()]
            all_rows = latest + reconciliation
            by_id = {}
            ids = sorted({row["id"] for row in all_rows})
            if ids:
                marks = ",".join("?" for _ in ids)
                attempts = conn.execute(
                    f"SELECT request_id, status, evidence_json, claimed_at FROM growth_apply_executions WHERE request_id IN ({marks})",
                    tuple(ids),
                ).fetchall()
                by_id = {row["request_id"]: _rowdict(row) for row in attempts}
            for row in all_rows:
                attempt = by_id.get(row["id"], {})
                row["execution_status"] = attempt.get("status")
                if row["action_type"] == "metrika_goal_create" and attempt:
                    row["metrika_goal_reconciliation"] = (
                        attempt["status"] == "unknown" or (attempt["status"] == "claimed"
                        and datetime.fromisoformat(attempt["claimed_at"]) <= _utc_now() - timedelta(minutes=5))
                    )
                if row["action_type"] == "creative_upload_video" and attempt:
                    row["video_upload_reconciliation"] = _upload_claim_can_recheck(
                        attempt["status"], attempt["claimed_at"], _video_upload_identity(attempt["evidence_json"]),
                    )
                if row["execution_status"] == "unknown" and row["action_type"] == "creative_attach":
                    row["attachment_reconciliation"] = bool(_attachment_recovery_evidence(attempt["evidence_json"]))
                if row["execution_status"] == "unknown" and row["action_type"] == "campaign_create":
                    row["draft_reconciliation"] = _created_draft_recovery_id(attempt["evidence_json"]) is not None
                    row["owner_draft_lookup"] = _draft_lookup_available(attempt["evidence_json"])
                if row["execution_status"] == "unknown" and row["action_type"] == "ad_draft_prepare":
                    row["prepared_ad_reconciliation"] = bool(_prepared_ad_recovery_evidence(attempt["evidence_json"]))
    return {
        "ok": True,
        "mode": GATEWAY_MODE,
        "dispatch_allowed": False,
        "kill_switch_enabled": policy.kill_switch_enabled,
        "policy": asdict(policy),
        "counts": {
            str(_rowdict(row).get("status")): int(_rowdict(row).get("n") or 0)
            for row in counts
        },
        "latest": latest,
        "execution_counts": execution_counts,
        "reconciliation": reconciliation,
    }


def build_apply_gateway_report(snapshot: dict[str, Any] | None = None) -> str:
    try:
        if snapshot is None:
            snapshot = apply_gateway_snapshot()
    except GrowthApplyGatewayUnavailable as exc:
        return "\n".join([
            "🛡 Guarded Apply Gateway",
            "Статус: DEGRADED",
            f"Причина: {exc}",
            "dispatch_allowed=False",
        ])
    counts = snapshot["counts"]
    lines = [
        "🛡 Guarded Apply Gateway",
        "",
        f"mode={snapshot['mode']}",
        f"dispatch_allowed={snapshot['dispatch_allowed']}",
        f"kill_switch_enabled={snapshot['kill_switch_enabled']}",
        "",
        f"pending: {int(counts.get('pending_review') or 0)}",
        f"approved: {int(counts.get('approved') or 0)}",
        f"rejected: {int(counts.get('rejected') or 0)}",
        f"expired: {int(counts.get('expired') or 0)}",
        "",
        "Approved — только согласование. Исполнение запускается отдельно и проверяется по ответу кабинета.",
    ]
    executions = snapshot.get("execution_counts")
    if executions is None:
        lines.append("История исполнения недоступна; отсутствие подтверждённых операций не доказано.")
    else:
        lines.append(f"Все попытки: подтверждено {executions.get('verified', 0)}, заблокировано {executions.get('blocked', 0)}, "
                     f"неопределено {executions.get('unknown', 0)}, в исполнении {executions.get('claimed', 0)}.")
        lines.append("Подтверждённое состояние кабинета не доказывает коммерческий эффект.")
    for item in snapshot.get("reconciliation", [])[:8]:
        lines.append(f"Требует внимания #{item['id']} / {item['action_type']} / {item.get('execution_status') or 'не подтверждено'}")
    for item in snapshot["latest"][:8]:
        lines.append(
            f"#{item.get('id')} {item.get('action_type')} / {item.get('target_platform')} / {item.get('status')}"
        )
    return "\n".join(lines)


def _campaign_adapter():
    from services.growth_yandex_campaigns import YandexCampaigns

    return YandexCampaigns.from_env()


def _provider_report_adapter(staff_id: int, provider: str):
    from services.growth_autopilot import _require_provider_report
    from services.growth_yandex_campaigns import CampaignBlocked

    owner = _require_provider_report(staff_id)
    if provider == "vk_ads":
        from services.growth_vk_campaigns import require_verified_contract
        require_verified_contract()
    if provider != "yandex_direct":
        raise CampaignBlocked("Неизвестный рекламный кабинет.")
    return owner, _campaign_adapter()


def read_provider_campaign_inventory(*, staff_id: int, provider: str = "yandex_direct") -> dict[str, Any]:
    """Authorized inventory, not proof of actual serving or permission to write."""
    from services.growth_autopilot import _check_report_scope

    owner, cabinet = _provider_report_adapter(staff_id, provider)
    campaigns = cabinet.list_campaign_inventory(account_scope=owner)
    _check_report_scope(staff_id, owner, cabinet)
    return {"provider": provider, "account_scope": owner, "campaigns": campaigns,
            "write_supported": True, "write_authorized": False}


def read_provider_campaign_insights(*, staff_id: int, provider: str = "yandex_direct",
                                    campaign_id: int, days: int = 7) -> dict[str, Any]:
    """Read-only completed days in Moscow; no external conversion identifiers."""
    from zoneinfo import ZoneInfo
    from services.growth_autopilot import _check_report_scope
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed

    owner, cabinet = _provider_report_adapter(staff_id, provider)
    if type(days) is not int or days not in (1, 7, 30):
        raise CampaignBlocked("Поддерживаются только периоды 1, 7 и 30 дней.")
    cabinet.require_target(campaign_id)
    until = _utc_now().astimezone(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
    since = until - timedelta(days=days - 1)

    def checked(method, *args):
        _check_report_scope(staff_id, owner, cabinet)
        result = method(*args)
        _check_report_scope(staff_id, owner, cabinet)
        return result

    summary = checked(cabinet.results, campaign_id, since, until)
    groups = checked(cabinet.list_ad_groups, campaign_id)
    ads = checked(cabinet.list_ads, campaign_id)
    if any(row["ad_group_id"] not in {group["ad_group_id"] for group in groups} for row in ads):
        raise CampaignUnconfirmed("Группы и объявления не совпадают; повторите чтение.")
    ad_performance = checked(cabinet.get_ad_performance, campaign_id, since, until)
    criterion_performance = checked(cabinet.get_keyword_performance, campaign_id, since, until)
    placement_performance = checked(cabinet.get_placement_performance, campaign_id, since, until)
    totals = None
    if summary["row_count"]:
        metrics = {key: summary[key] for key in ("impressions", "clicks", "spend_minor")}
        totals = {**metrics, **cabinet._performance_ratios(metrics)}
    return {"provider": provider, "campaign_id": campaign_id, "since": since.isoformat(), "until": until.isoformat(),
            "state": summary["state"], "moderation": summary["moderation"], "currency": "RUB",
            "totals": totals, "ad_groups": groups, "ads": ads, "ad_performance": ad_performance,
            "keyword_performance": criterion_performance, "placement_performance": placement_performance,
            "provider_conversions": "not_requested_privacy", "write_supported": True, "write_authorized": False}


def campaign_action_permission(action: str) -> str | None:
    from services.admin_permissions import (
        GROWTH_AD_BUDGET_PERMISSION,
        GROWTH_AD_CREATE_PERMISSION,
        GROWTH_AD_CREATIVE_PERMISSION,
        GROWTH_AD_LAUNCH_PERMISSION,
        GROWTH_AD_PAUSE_PERMISSION,
        GROWTH_AD_RESUME_PERMISSION,
        GROWTH_METRIKA_GOAL_PERMISSION,
    )

    return {
        "metrika_goal_create": GROWTH_METRIKA_GOAL_PERMISSION,
        "campaign_create": GROWTH_AD_CREATE_PERMISSION,
        "ad_draft_prepare": GROWTH_AD_CREATE_PERMISSION,
        "campaign_launch": GROWTH_AD_LAUNCH_PERMISSION,
        "campaign_pause": GROWTH_AD_PAUSE_PERMISSION,
        "campaign_resume": GROWTH_AD_RESUME_PERMISSION,
        "budget_change": GROWTH_AD_BUDGET_PERMISSION,
        "creative_attach": GROWTH_AD_CREATIVE_PERMISSION,
        "creative_upload_video": GROWTH_AD_CREATIVE_PERMISSION,
    }.get(action)



def require_campaign_operator(user_id: int, action: str) -> None:
    from services.admin import is_superadmin, staff_roles
    from services.admin_permissions import has_explicit_allowed_perm

    permission = campaign_action_permission(action)
    if not permission or not (is_superadmin(user_id) or (
        staff_roles(user_id) & {"admin", "marketing"}
        and has_explicit_allowed_perm(user_id, permission)
    )):
        raise PermissionError("Нет права на это рекламное действие.")


def _require_moderation_policy() -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    policy = current_apply_policy()
    if policy.kill_switch_enabled or not policy.allow_campaign_launch:
        raise CampaignBlocked("Отправка на модерацию отключена.")


def _list_campaign_choices(offset: int) -> tuple[list[tuple[int, str]], bool]:
    if type(offset) is not int or not 0 <= offset < 10000 or offset % 8:
        raise ValueError("Некорректная страница списка кампаний.")
    return _campaign_adapter().campaign_choices(offset)


def list_moderation_campaigns(*, actor: int, offset: int) -> tuple[list[tuple[int, str]], bool]:
    require_campaign_operator(actor, "campaign_launch")
    _require_moderation_policy()
    return _list_campaign_choices(offset)


def list_preparation_campaigns(*, actor: int, offset: int) -> tuple[list[tuple[int, str]], bool]:
    require_campaign_operator(actor, "ad_draft_prepare")
    return _list_campaign_choices(offset)


def _require_campaign_control(actor: int, action: str) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    if action not in {"campaign_pause", "campaign_resume", "budget_change"}:
        raise CampaignBlocked("Неизвестное действие кампании.")
    require_campaign_operator(actor, action)
    policy = current_apply_policy()
    if policy.kill_switch_enabled:
        raise CampaignBlocked("Управление рекламой через бота отключено.")
    if action in {"campaign_pause", "campaign_resume"} and not policy.allow_pause_resume:
        raise CampaignBlocked("Остановка и возобновление через бота отключены. Проверьте кабинет.")
    if action == "budget_change" and (policy.max_abs_budget_delta_minor <= 0 or policy.max_budget_delta_pct <= 0):
        raise CampaignBlocked("Изменения бюджета через бота отключены.")


def list_campaign_control_choices(*, actor: int, action: str, offset: int) -> tuple[list[tuple[int, str]], bool]:
    _require_campaign_control(actor, action)
    return _list_campaign_choices(offset)


def preview_emergency_pause_candidates(*, actor: int) -> list[dict[str, Any]]:
    """Read the same configured/verified targets as individual pause requests."""
    _require_campaign_control(actor, "campaign_pause")
    return _campaign_adapter().active_pause_candidates()


def preview_campaign_control(*, actor: int, action: str, campaign_id: int) -> dict[str, Any]:
    from services.growth_yandex_campaigns import bounded_int

    _require_campaign_control(actor, action)
    adapter = _campaign_adapter()
    target = bounded_int(campaign_id)
    candidate = adapter.campaign_control_candidate(target, action)
    _require_network_origin(adapter.account, target, candidate)
    if action == "campaign_resume":
        _check_resume_tariffs(adapter, target, candidate)
    return candidate


def search_preparation_regions(*, actor: int, query: str) -> list[tuple[int, str]]:
    require_campaign_operator(actor, "ad_draft_prepare")
    return _campaign_adapter().target_regions(query)


def _verified_draft_record(account: str, campaign_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:

    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            return None
        rows = conn.execute(
            """SELECT r.payload_json, e.evidence_json FROM growth_apply_executions e
               JOIN growth_apply_requests r ON r.id=e.request_id
               WHERE e.target_key=? AND e.status='verified' AND r.status='approved'
                 AND r.target_platform='yandex_direct' AND r.action_type='campaign_create' AND r.target_ref='0'
               LIMIT 2""",
            (f"yandex_direct:{account}:{campaign_id}",),
        ).fetchall()
    if len(rows) != 1:
        return None
    try:
        payload, proof = json.loads(rows[0]["payload_json"]), json.loads(rows[0]["evidence_json"])
        if (not isinstance(payload, dict) or not isinstance(proof, dict)
                or payload.get("intent") != "direct_campaign_weekly_v2" or payload.get("account") != account
                or type(proof.get("campaign_id")) is not int or proof["campaign_id"] != campaign_id
                or proof.get("draft") is not True or proof.get("state") != "OFF"):
            return None
        return payload, proof
    except (TypeError, ValueError, RecursionError):
        return None


def verified_managed_campaign_ids(account: str) -> frozenset[int]:
    """Only our durable, approved and exact read-back verified new drafts.

    Preexisting cabinet campaigns and legacy target=0 creation receipts are
    never silently adopted. Ambiguous duplicate proof cannot authorize writes.
    """
    prefix = f"yandex_direct:{account}:"
    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            return frozenset()
        rows = conn.execute(
            """SELECT e.target_key,r.payload_json,e.evidence_json FROM growth_apply_executions e
               JOIN growth_apply_requests r ON r.id=e.request_id
               WHERE substr(e.target_key,1,?)=? AND e.status='verified' AND r.status='approved'
                 AND r.target_platform='yandex_direct' AND r.action_type='campaign_create' AND r.target_ref='0'
                 AND COALESCE(e.finished_at,'')<>'' LIMIT 101""", (len(prefix), prefix)
        ).fetchall()
    from services.growth_yandex_campaigns import CampaignBlocked
    if len(rows) > 100:
        raise CampaignBlocked("Список зарегистрированных черновиков превышает проверяемый предел.")
    ids: set[int] = set()
    seen: set[int] = set()
    duplicates: set[int] = set()
    for row in rows:
        try:
            target = str(row["target_key"])[len(prefix):]
            if not re.fullmatch(r"[1-9][0-9]{0,17}", target):
                continue
            cid = int(target)
            if cid in seen:
                duplicates.add(cid)
            seen.add(cid)
            payload, proof = json.loads(row["payload_json"]), json.loads(row["evidence_json"])
            if (not isinstance(payload, dict) or not isinstance(proof, dict)
                    or payload.get("account") != account or payload.get("intent") != "direct_campaign_weekly_v2"
                    or type(proof.get("campaign_id")) is not int or proof["campaign_id"] != cid
                    or proof.get("draft") is not True or proof.get("state") != "OFF"
                    or type(proof.get("weekly_budget_minor")) is not int
                    or proof["weekly_budget_minor"] <= 0 or proof["weekly_budget_minor"] != payload.get("weekly_budget_minor")
                    or not (proof.get("changed") is True or proof.get("observed_only") is True)):
                continue
            ids.add(cid)
        except (ValueError, TypeError, RecursionError):
            continue
    return frozenset(ids - duplicates)


def _verified_draft_idea(account: str, campaign_id: int) -> dict[str, Any] | None:
    from services.ai_copywriter import validate_direct_ad_idea

    row = _verified_draft_record(account, campaign_id)
    if row is None:
        return None
    payload, _ = row
    try:
        return dict(validate_direct_ad_idea({
            "name": payload.get("draft_name"), **{key: payload.get(f"brief_{key}") for key in _DRAFT_BRIEF_FIELDS},
        }))
    except (TypeError, ValueError, RecursionError):
        return None


def _require_network_origin(account: str, campaign_id: int, candidate: dict[str, Any]) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked, placement_payload

    binding = placement_payload(candidate)
    if not binding:
        return
    row = _verified_draft_record(account, campaign_id)
    if row is None or any(placement_payload(value) != binding for value in row):
        raise CampaignBlocked("Нужен подтверждённый черновик РСЯ, созданный через этот бот с тем же лимитом клика.")


_DRAFT_BRIEF_FIELDS = ("angle", "keyword", "title", "text")


def preview_ad_preparation(*, actor: int, campaign_id: int) -> dict[str, Any]:
    from services.growth_yandex_campaigns import bounded_int

    require_campaign_operator(actor, "ad_draft_prepare")
    adapter = _campaign_adapter()
    target = bounded_int(campaign_id)
    candidate = adapter.preparation_candidate(target)
    _require_network_origin(adapter.account, target, candidate)
    idea = _verified_draft_idea(adapter.account, target)
    return {**candidate, "draft_idea": idea} if idea else candidate


def _verified_creative_attachments(account: str, campaign_id: int) -> list[Any]:
    # Eligibility depends on the entire campaign history, not the last page
    # of the admin journal. Deleted and later-created ads may leave older
    # verified image/video bindings in use.
    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            return []
        return conn.execute(
            """SELECT e.evidence_json, r.payload_json FROM growth_apply_executions e
               JOIN growth_apply_requests r ON r.id=e.request_id
               WHERE e.target_key=? AND e.status='verified' AND r.action_type='creative_attach'
                 AND r.target_platform='yandex_direct' AND r.status='approved'
               ORDER BY e.finished_at DESC, e.request_id DESC""",
            (f"yandex_direct:{account}:{campaign_id}",),
        ).fetchall()


def _approved_video_creative(account: str, campaign_id: int, ad_id: int) -> int | None:
    rows = _verified_creative_attachments(account, campaign_id)
    for row in rows:
        record = json.loads(row["evidence_json"])
        if (isinstance(record, dict) and record.get("video_attached") is True
                and record.get("campaign_id") == campaign_id and record.get("ad_id") == ad_id):
            creative_id = record.get("video_creative_id")
            if type(creative_id) is int and creative_id > 0:
                return creative_id
    return None


def preview_ad_draft_copy(
    *, region_id: object, bid_minor: object, keyword: object, title: str, text: str,
    targeting_profile: str | None = None,
) -> dict[str, Any]:
    """Bind the shown copy, optional tariff templates and selected profile."""
    from services.growth_yandex_campaigns import CampaignBlocked, targeting_profile_payload, validate_ad_draft
    from services.practice_price_copy import resolve_practice_price_refs

    sources = [" ".join(value.split()) for value in (title, text)]
    if any(len(value) > 320 for value in sources):
        raise CampaignBlocked("Слишком длинный шаблон объявления.")
    try:
        # The existing price resolver uses one catalog snapshot for both fields.
        materialized, _ = resolve_practice_price_refs("\n".join(sources))
    except (ValueError, KeyError) as exc:
        raise CampaignBlocked("Проверьте ссылку на цену публичного пакета.") from exc
    headline, body = materialized.split("\n", 1)
    result = validate_ad_draft(region_id=region_id, bid_minor=bid_minor, keyword=keyword, title=headline, text=body)
    result.update(targeting_profile_payload(targeting_profile))
    for field, source in zip(("ad_title", "ad_text"), sources, strict=True):
        if "[[price:" in source:
            result[f"{field}_template"] = source
    return result


def _check_prepared_copy_price(payload: dict[str, Any]) -> None:
    if "ad_title_template" not in payload and "ad_text_template" not in payload:
        return
    from services.growth_yandex_campaigns import CampaignBlocked

    try:
        current = preview_ad_draft_copy(
            region_id=payload["region_id"], bid_minor=payload["bid_minor"], keyword=payload["keyword"],
            title=payload.get("ad_title_template", payload["ad_title"]),
            text=payload.get("ad_text_template", payload["ad_text"]),
        )
    except (KeyError, ValueError) as exc:
        raise CampaignBlocked("Не удалось подтвердить цену в тексте объявления.") from exc
    if any(current[key] != payload[key] for key in ("ad_title", "ad_text")):
        raise CampaignBlocked("Тариф в тексте изменился. Подготовьте новый черновик с актуальной ценой.")


def _verified_ad_preparations(account: str, campaign_id: int) -> list[tuple[int, dict[str, Any]]]:
    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            return []
        rows = conn.execute(
            """SELECT e.evidence_json, r.payload_json FROM growth_apply_executions e
               JOIN growth_apply_requests r ON r.id=e.request_id
               WHERE e.target_key=? AND e.status='verified' AND r.action_type='ad_draft_prepare'
                 AND r.target_platform='yandex_direct' AND r.status='approved' ORDER BY r.id""",
            (f"yandex_direct:{account}:{campaign_id}",),
        ).fetchall()
    result = []
    for row in rows:
        evidence, prepared = json.loads(row["evidence_json"]), json.loads(row["payload_json"])
        expected_ad = evidence.get("ad_id")
        if evidence.get("ad_draft_ready") is True and type(expected_ad) is int and expected_ad > 0:
            result.append((expected_ad, prepared))
    return result


def _verified_price_copy(account: str, campaign_id: int) -> list[tuple[int, dict[str, Any]]]:
    return [(ad_id, prepared) for ad_id, prepared in _verified_ad_preparations(account, campaign_id)
            if any(key in prepared for key in ("ad_title_template", "ad_text_template"))]


def _check_ad_price_copy(prepared: dict[str, Any], snapshot: dict[str, Any]) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    _check_prepared_copy_price(prepared)
    if any(prepared.get(key) != snapshot.get(key) for key in ("ad_title", "ad_text")):
        raise CampaignBlocked("Текст с ценой изменён вне заявки. Подготовьте новый черновик.")
    if "landing_url" in prepared and prepared["landing_url"] != snapshot.get("landing_url"):
        raise CampaignBlocked("Посадочная ссылка объявления изменилась вне заявки.")


def _check_moderation_prices(account: str, campaign_id: int, ad_id: int, snapshot: dict[str, Any]) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked, require_prepared_targeting_profile

    for expected_ad, prepared in _verified_ad_preparations(account, campaign_id):
        if expected_ad == ad_id and prepared.get("targeting_profile"):
            if prepared["bid_minor"] != snapshot.get("bid_minor"):
                raise CampaignBlocked("Ставка ручной фразы изменилась после настройки точного профиля.")
            require_prepared_targeting_profile(prepared, snapshot.get("targeting"))
    _check_attached_image_price(account, campaign_id, ad_id, snapshot.get("image_hash"))
    if snapshot.get("placement") == "network" and snapshot.get("video_creative_id") is not None:
        _check_network_video(account, campaign_id, ad_id, snapshot["video_creative_id"])
    for expected_ad, prepared in _verified_price_copy(account, campaign_id):
        if expected_ad == ad_id:
            _check_ad_price_copy(prepared, snapshot)


def _verified_image_references(account: str, campaign_id: int) -> list[tuple[int, str, object]]:
    images = []
    for row in _verified_creative_attachments(account, campaign_id):
        evidence = _attachment_recovery_evidence(row["evidence_json"])
        ad_id, image_hash = evidence.get("ad_id"), evidence.get("image_hash")
        if evidence.get("campaign_id") == campaign_id and type(ad_id) is int and ad_id > 0 and isinstance(image_hash, str):
            reference = json.loads(row["payload_json"]).get("rendered_image")
            images.append((ad_id, image_hash, reference))
    return images


def campaign_tariff_review(*, actor: int, offset: int) -> tuple[list[dict[str, Any]], bool]:
    """Read-only review of recorded tariff bindings, not the live ad inventory."""
    from services.growth_yandex_campaigns import CampaignBlocked
    from services.practice_package_prices import price_snapshot

    for action in ("campaign_launch", "campaign_resume", "creative_attach", "campaign_pause"):
        try:
            require_campaign_operator(actor, action)
        except PermissionError:
            continue
        break
    else:
        raise PermissionError("Нет права на проверку рекламных материалов.")
    if type(offset) is not int or not 0 <= offset < 10000 or offset % 8:
        raise ValueError("Некорректная страница списка кампаний.")
    adapter = _campaign_adapter()
    with db() as conn:
        ensure_schema(conn)
        if not table_exists(conn, "growth_apply_executions"):
            raise GrowthApplyGatewayUnavailable("growth_apply_executions_schema_not_migrated")
    # Each material can carry multiple historical price references. A review
    # must not show a mixture of catalog revisions if another operator edits
    # prices during this read. Revisions are append-only, so comparison also
    # detects a change back to the original amount.
    price_revision = price_snapshot()
    allowed = sorted(adapter.allowed_ids)
    rows = []
    for campaign_id in allowed[offset:offset + 8]:
        copy = _verified_price_copy(adapter.account, campaign_id)
        images = _verified_image_references(adapter.account, campaign_id)
        recorded: set[int] = set()
        stale_copy: set[int] = set()
        stale_image: set[int] = set()
        stale_video: set[int] = set()
        video_recorded: set[int] = set()
        for ad_id, prepared in copy:
            recorded.add(ad_id)
            try:
                _check_prepared_copy_price(prepared)
            except CampaignBlocked:
                stale_copy.add(ad_id)
        for ad_id, _, reference in images:
            if not _requires_image_price_proof(reference):
                continue
            recorded.add(ad_id)
            try:
                _require_current_render_price(reference)
            except CampaignBlocked:
                stale_image.add(ad_id)
        from services.metrotherapy_visual_creatives import require_current_image_price
        for evidence, payload, _ in _verified_video_uploads(adapter.account):
            reference = payload.get("rendered_video")
            if evidence["campaign_id"] != campaign_id or not _requires_image_price_proof(reference):
                continue
            video_ad = evidence["ad_id"]
            recorded.add(video_ad)
            video_recorded.add(video_ad)
            try:
                require_current_image_price(reference, media="видео")
            except ValueError:
                stale_video.add(video_ad)
        rows.append({"campaign_id": campaign_id, "recorded": len(recorded),
                     "stale_copy": len(stale_copy), "stale_image": len(stale_image),
                     **({"stale_video": len(stale_video)} if video_recorded else {})})
    require_campaign_operator(actor, action)
    if _campaign_adapter() != adapter:
        raise CampaignBlocked("Кабинет изменился во время проверки.")
    if price_snapshot() != price_revision:
        raise CampaignBlocked("Тарифы изменились во время проверки.")
    return rows, offset + 8 < len(allowed)


def _requires_image_price_proof(reference: object) -> bool:
    return reference is not None and (not isinstance(reference, dict) or reference.get("price") is not None)


def _check_network_video(account: str, campaign_id: int, ad_id: int, creative_id: int) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    for row in _verified_creative_attachments(account, campaign_id):
        evidence, payload = json.loads(row["evidence_json"]), json.loads(row["payload_json"])
        if (evidence.get("video_attached") is True and evidence.get("campaign_id") == campaign_id
                and evidence.get("ad_id") == ad_id and evidence.get("video_creative_id") == creative_id
                and evidence.get("video_id") == payload.get("video_id")):
            bound = _bound_uploaded_video(account, campaign_id, ad_id, evidence["video_id"])
            if bound and all(payload.get(key) == value for key, value in bound.items()):
                return
    raise CampaignBlocked("Нужна подтверждённая загрузка и прикрепление видео студии именно к этому объявлению.")


def verified_moderation_receipt(row: dict[str, Any], account: str, campaign_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The same bound moderation proof for all operator observations."""
    from services.growth_apply_gateway_core import normalize_direct_targeting
    from services.growth_yandex_campaigns import MODERATION_MATERIAL_FIELDS, OPTIONAL_MODERATION_FIELDS

    try:
        saved, receipt = (json.loads(row[key]) for key in ("payload_json", "evidence_json"))
        if (row.get("target_ref") == str(campaign_id) and isinstance(saved, dict) and isinstance(receipt, dict)
                and saved.get("moderation_review") == "bound_v1"
                and saved.get("intent") == "direct_campaign_weekly_v2" and saved.get("account") == account
                and type(saved.get("ad_id")) is int and saved['ad_id'] > 0
                and type(receipt.get("ad_id")) is int and receipt['ad_id'] == saved['ad_id']
                and type(receipt.get("campaign_id")) is int and receipt['campaign_id'] == campaign_id
                and receipt.get("moderation") in ("MODERATION", "ACCEPTED", "REJECTED")
                and normalize_direct_targeting(saved.get("targeting")) == saved.get("targeting")
                and all(key in saved for key in MODERATION_MATERIAL_FIELDS if key not in OPTIONAL_MODERATION_FIELDS)):
            return saved, receipt
    except (ValueError, KeyError, TypeError):
        pass
    return None


def _reviewed_moderation_rows(conn: Any, account: str, campaign_id: int, *, before_id: int = 0,
                              page: bool = False) -> list[dict[str, Any]] | None:
    if not table_exists(conn, "growth_apply_executions"):
        return None
    rows = conn.execute(
        """SELECT r.id AS request_id,r.target_ref,r.payload_json,e.evidence_json,e.finished_at
           FROM growth_apply_executions e JOIN growth_apply_requests r ON r.id=e.request_id
           WHERE e.target_key=? AND e.status='verified' AND r.action_type='campaign_launch'
             AND r.target_platform='yandex_direct' AND r.status='approved' AND (?=0 OR r.id<?)
             AND (?=0 OR (r.id>0 AND r.id<1000000000000000000))
           ORDER BY r.id DESC LIMIT ?""",
        (f"yandex_direct:{account}:{campaign_id}", before_id, before_id, int(page), 9 if page else 2**31-1),
    ).fetchall()
    return [_rowdict(row) for row in rows]


def reviewed_moderation_rows(account: str, campaign_id: int) -> list[dict[str, Any]] | None:
    """One read owner for resume admission and operator comparison evidence."""
    with db() as conn:
        return _reviewed_moderation_rows(conn, account, campaign_id)


def _latest_moderation_observation(conn: Any, request_id: int, campaign_id: int, ad_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT details_json FROM growth_apply_audit
           WHERE request_id=? AND event_type='moderation_observed' ORDER BY id DESC LIMIT 1""",
        (request_id,),
    ).fetchone()
    if not row:
        return None
    try:
        evidence = json.loads(row["details_json"])
        if (not isinstance(evidence, dict) or type(evidence.get("campaign_id")) is not int or evidence["campaign_id"] != campaign_id
                or type(evidence.get("ad_id")) is not int or evidence["ad_id"] != ad_id
                or evidence.get("moderation") not in ("MODERATION", "ACCEPTED", "REJECTED")
                or evidence.get("campaign_state") not in ("ON", "OFF", "SUSPENDED")
                or evidence.get("ad_state") not in ("ON", "OFF", "SUSPENDED")):
            return None
        at = datetime.fromisoformat(str(evidence.get("observed_at") or ""))
        if at.tzinfo is None or at > _utc_now():
            return None
        return {"moderation": evidence["moderation"], "observed_at": at.isoformat(),
                "campaign_state": evidence["campaign_state"], "ad_state": evidence["ad_state"]}
    except (ValueError, TypeError, KeyError):
        return None


def moderation_history_campaigns(*, staff_id: int, offset: int = 0) -> tuple[list[int], bool]:
    """The configured scope is sufficient to read local history when Direct is unavailable."""
    from services.growth_autopilot import _require_provider_report, _check_report_scope
    from services.growth_yandex_campaigns import YandexCampaigns, CampaignBlocked

    owner = _require_provider_report(staff_id)
    adapter = YandexCampaigns.from_env()
    if type(offset) is not int or not 0 <= offset < 10000 or offset % 8:
        raise CampaignBlocked("Некорректная страница списка кампаний.")
    ids = sorted(adapter.allowed_ids)
    _check_report_scope(staff_id, owner, adapter)
    return ids[offset:offset+8], offset + 8 < len(ids)


def moderation_history_page(*, staff_id: int, campaign_id: int, before_id: int = 0) -> tuple[list[dict[str, Any]], int | None]:
    from services.growth_autopilot import _require_provider_report, _check_report_scope
    from services.growth_yandex_campaigns import YandexCampaigns, CampaignBlocked, bounded_int

    owner = _require_provider_report(staff_id)
    adapter = YandexCampaigns.from_env()
    campaign_id = bounded_int(campaign_id)
    adapter.require_target(campaign_id)
    if type(before_id) is not int or not 0 <= before_id < 10**18:
        raise CampaignBlocked("Некорректная страница истории модерации.")
    with db() as conn:
        rows = _reviewed_moderation_rows(conn, adapter.account, campaign_id, before_id=before_id, page=True)
        if rows is None:
            raise GrowthApplyGatewayUnavailable("growth_apply_executions_schema_not_migrated")
        results = []
        for row in rows[:8]:
            bound = verified_moderation_receipt(row, adapter.account, campaign_id)
            if row["target_ref"] != str(campaign_id) or not bound:
                # Preserve visibility of an ambiguous local receipt without
                # returning its contents or offering a provider action.
                results.append({"request_id": row["request_id"], "complete": False})
                continue
            payload, receipt = bound
            results.append({"request_id": row["request_id"], "complete": True, "ad_id": payload["ad_id"],
                            "initial": receipt["moderation"], "last": _latest_moderation_observation(conn, row["request_id"], campaign_id, payload["ad_id"])})
    _check_report_scope(staff_id, owner, adapter)
    return results, rows[7]["request_id"] if len(rows) > 8 else None


def _moderation_followup_row(conn: Any, request_id: int) -> dict[str, Any]:
    row = conn.execute(
        """SELECT r.id AS request_id,r.target_ref,r.payload_json,e.evidence_json,e.target_key,e.finished_at
           FROM growth_apply_executions e JOIN growth_apply_requests r ON r.id=e.request_id
           WHERE r.id=? AND e.status='verified' AND r.action_type='campaign_launch'
             AND r.target_platform='yandex_direct' AND r.status='approved'""", (request_id,)
    ).fetchone()
    return _rowdict(row)


def observe_reviewed_moderation(*, staff_id: int, request_id: int) -> dict[str, Any]:
    """Append a current exact-material observation, never replay the provider write.

    The previous execution proof is immutable. A manual observation is a
    timestamped sample in the existing audit owner, not a lifecycle claim or
    an authorization. Each distinct button read can leave its own sample.
    """
    from services.growth_autopilot import _require_provider_report, _check_report_scope
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, YandexCampaigns, bounded_int

    owner = _require_provider_report(staff_id)
    request_id = bounded_int(request_id)
    adapter = YandexCampaigns.from_env()
    with db() as conn:
        ensure_schema(conn)
        row = _moderation_followup_row(conn, request_id)
    try:
        campaign_id = bounded_int(row.get("target_ref"))
        adapter.require_target(campaign_id)
        bound = verified_moderation_receipt(row, adapter.account, campaign_id)
        if row.get("target_key") != f"yandex_direct:{adapter.account}:{campaign_id}" or bound is None:
            raise CampaignBlocked("Нет подтверждённой заявки в текущем кабинете.")
    except CampaignBlocked as exc:
        raise CampaignBlocked("Нет подтверждённой заявки в текущем кабинете.") from exc
    payload, initial = bound
    observed = adapter.observe_moderated_material(campaign_id, payload)
    _check_report_scope(staff_id, owner, adapter)
    if observed != adapter.observe_moderated_material(campaign_id, payload):
        raise CampaignUnconfirmed("Статус изменился во время чтения. Откройте проверку заново.")
    _check_report_scope(staff_id, owner, adapter)
    with db() as conn, tx(conn):
        if _moderation_followup_row(conn, request_id) != row:
            raise CampaignUnconfirmed("Подтверждённая заявка изменилась во время чтения.")
        # No write has occurred before this fresh role check (permission
        # reads may reuse the thread's PostgreSQL connection).
        _check_report_scope(staff_id, owner, adapter)
        if _moderation_followup_row(conn, request_id) != row:
            raise CampaignUnconfirmed("Подтверждённая заявка изменилась во время чтения.")
        observed_at = _utc_now().isoformat()
        _audit(conn, request_id=request_id, event_type="moderation_observed", actor_id=staff_id,
               before_status="approved", after_status="approved", details={**observed, "observed_at": observed_at})
    return {**observed, "request_id": request_id, "initial": initial["moderation"], "observed_at": observed_at}


def _check_reviewed_resume(adapter: Any, campaign_id: int, placement: dict[str, Any]) -> bool:
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, bounded_int, placement_payload

    network = placement.get("placement") == "network"
    if network:
        _require_network_origin(adapter.account, campaign_id, placement)
    rows = reviewed_moderation_rows(adapter.account, campaign_id)
    if rows is None:
        if network:
            raise CampaignBlocked("Нет подтверждённой заявки на модерацию РСЯ.")
        return False
    if not network:
        # Legacy manually managed Search campaigns lack a bot-bound targeting
        # snapshot. Preserve their existing controls without claiming parity.
        rows = [row for row in rows if isinstance(json.loads(row["payload_json"]).get("targeting"), dict)]
        if not rows:
            return False
    if len(rows) != 1:
        raise CampaignBlocked("Нужна одна подтверждённая отправка объявления на модерацию.")
    approved, evidence = json.loads(rows[0]["payload_json"]), json.loads(rows[0]["evidence_json"])
    ad_id = approved.get("ad_id")
    if (type(ad_id) is not int or ad_id <= 0 or evidence.get("campaign_id") != campaign_id or evidence.get("ad_id") != ad_id
            or placement_payload(approved) != placement_payload(placement) or approved.get("moderation_review") != "bound_v1"):
        raise CampaignBlocked("Модерация не подтверждена для этого объявления или размещения.")
    try:
        snapshot = adapter.moderation_snapshot(campaign_id, ad_id, bounded_int(placement.get("weekly_budget_minor")),
                                               approved_video_creative_id=approved.get("video_creative_id"), resuming=True)
    except CampaignUnconfirmed as exc:
        raise CampaignBlocked("Не удалось подтвердить согласованное объявление перед возобновлением.") from exc
    if any(approved.get(key) != value for key, value in snapshot.items()):
        raise CampaignBlocked("Согласованное объявление или таргетинг изменились. Нужна новая модерация.")
    _check_moderation_prices(adapter.account, campaign_id, ad_id, approved)
    return True


def _check_resume_tariffs(adapter: Any, campaign_id: int, candidate: dict[str, Any] | None = None) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed

    if candidate and _check_reviewed_resume(adapter, campaign_id, candidate):
        return

    # This runtime's campaign strategy verifies Search with Network OFF.
    # An attached Studio video has a separate placement gate regardless of price.
    for row in _verified_creative_attachments(adapter.account, campaign_id):
        evidence = _attachment_recovery_evidence(row["evidence_json"])
        payload = json.loads(row["payload_json"])
        if evidence.get("video_attached") is True and payload.get("uploaded_video_request_id"):
            from services.growth_yandex_campaigns import require_direct_moderation_placement
            require_direct_moderation_placement(evidence.get("video_creative_id"))
    copy = _verified_price_copy(adapter.account, campaign_id)
    images = _verified_image_references(adapter.account, campaign_id)
    priced_images = {ad_id for ad_id, _, reference in images if _requires_image_price_proof(reference)}
    priced_ads = {ad_id for ad_id, _ in copy} | priced_images
    if not priced_ads:
        return  # The bot does not claim to verify manually authored prices.
    if len(priced_ads) != 1:
        raise CampaignBlocked("В кампании несколько объявлений с тарифом. Нужна ручная сверка.")
    ad_id = next(iter(priced_ads))
    try:
        snapshot = adapter.resumable_advertised_copy(campaign_id, ad_id)
    except CampaignUnconfirmed as exc:
        raise CampaignBlocked("Не удалось проверить цену объявления. Возобновления не было.") from exc
    for _, prepared in copy:
        _check_ad_price_copy(prepared, snapshot)
    if ad_id in priced_images:
        _check_image_reference_price(images, ad_id, snapshot["image_hash"])


def _require_current_render_price(reference: object) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked
    from services.metrotherapy_visual_creatives import require_current_image_price

    try:
        require_current_image_price(reference)
    except ValueError as exc:
        raise CampaignBlocked(str(exc)) from exc


def _check_image_reference_price(
    images: list[tuple[int, str, object]], ad_id: int, image_hash: object,
) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    known_priced_image = matched = False
    for image_ad, verified_hash, reference in images:
        if image_ad != ad_id:
            continue
        if verified_hash == image_hash:
            # Identical provider image bytes retain their original price
            # binding even if later reattached without studio metadata.
            _require_current_render_price(reference)
            matched = True
        known_priced_image |= _requires_image_price_proof(reference)
    if known_priced_image and not matched:
        raise CampaignBlocked("Макет изменён вне согласованной заявки. Подготовьте новый черновик.")


def _check_attached_image_price(account: str, campaign_id: int, ad_id: int, image_hash: object) -> None:
    _check_image_reference_price(_verified_image_references(account, campaign_id), ad_id, image_hash)


def preview_moderation_candidate(*, actor: int, campaign_id: int) -> dict[str, Any]:
    from services.growth_yandex_campaigns import bounded_int

    require_campaign_operator(actor, "campaign_launch")
    _require_moderation_policy()
    adapter = _campaign_adapter()
    candidate = adapter.moderation_candidate(
        bounded_int(campaign_id),
        approved_video=lambda cid, ad_id: _approved_video_creative(adapter.account, cid, ad_id),
    )
    _require_network_origin(adapter.account, candidate["campaign_id"], candidate["snapshot"])
    _check_moderation_prices(adapter.account, candidate["campaign_id"], candidate["ad_id"], candidate["snapshot"])
    return candidate


def _require_creative_attachment(actor: int) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    require_campaign_operator(actor, "creative_attach")
    policy = current_apply_policy()
    if not policy.allow_creative_rotate or policy.kill_switch_enabled:
        raise CampaignBlocked("Прикрепление креативов отключено.")


def list_creative_attachment_campaigns(*, actor: int, offset: int) -> tuple[list[tuple[int, str]], bool]:
    _require_creative_attachment(actor)
    return _list_campaign_choices(offset)


def preview_image_attachment(*, actor: int, campaign_id: int) -> dict[str, Any]:
    from services.growth_yandex_campaigns import bounded_int

    _require_creative_attachment(actor)
    return _campaign_adapter().image_attachment_candidate(bounded_int(campaign_id))


def preview_video_attachment(*, actor: int, campaign_id: int) -> dict[str, Any]:
    from services.growth_yandex_campaigns import bounded_int

    _require_creative_attachment(actor)
    adapter = _campaign_adapter()
    candidate = adapter.video_attachment_candidate(bounded_int(campaign_id))
    _require_network_origin(adapter.account, candidate["campaign_id"], candidate)
    return candidate


def _verified_video_uploads(account: str) -> list[tuple[dict[str, Any], dict[str, Any], int]]:
    prefix = f"yandex_direct:{account}:"
    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            return []
        rows = conn.execute(
            """SELECT e.evidence_json,e.target_key,r.payload_json,r.id FROM growth_apply_executions e
               JOIN growth_apply_requests r ON r.id=e.request_id
               WHERE substr(e.target_key,1,?)=? AND e.status='verified'
                 AND r.action_type='creative_upload_video' AND r.target_platform='yandex_direct'
                 AND r.status='approved' ORDER BY e.finished_at DESC,e.request_id DESC""",
            (len(prefix), prefix),
        ).fetchall()
    result = []
    for row in rows:
        evidence = _video_upload_identity(row["evidence_json"])
        payload = json.loads(row["payload_json"])
        if (evidence.get("video_uploaded") is True and evidence.get("video_upload_status") == "READY"
                and isinstance(payload, dict) and payload.get("account") == account
                and row["target_key"] == f"{prefix}{evidence.get('campaign_id')}"
                and payload.get("creative_sha256") == evidence.get("creative_sha256")
                and payload.get("ad_id") == evidence.get("ad_id")):
            result.append((evidence, payload, int(row["id"])))
    return result


def _ensure_video_not_uploaded(account: str, campaign_id: int, ad_id: int, identity: str) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked

    if any(evidence["campaign_id"] == campaign_id and evidence["ad_id"] == ad_id
           and evidence["creative_sha256"] == identity for evidence, _, _ in _verified_video_uploads(account)):
        raise CampaignBlocked("Это видео уже загружено для данного черновика. Выберите его в готовых видео.")


def _bound_uploaded_video(account: str, campaign_id: int, ad_id: int, video_id: str) -> dict[str, Any]:
    from services.growth_yandex_campaigns import CampaignBlocked, placement_payload
    from services.metrotherapy_visual_creatives import require_current_image_price

    for evidence, payload, request_id in _verified_video_uploads(account):
        if evidence["video_id"] != video_id:
            continue
        if evidence["campaign_id"] != campaign_id or evidence["ad_id"] != ad_id:
            raise CampaignBlocked("Видео студии согласовано для другого черновика.")
        reference = payload.get("rendered_video")
        try:
            require_current_image_price(reference, media="видео")
        except ValueError as exc:
            raise CampaignBlocked(str(exc)) from exc
        return {"uploaded_video_request_id": request_id, "creative_sha256": evidence["creative_sha256"], **placement_payload(payload),
                **({"rendered_video": reference} if reference is not None else {})}
    return {}


def video_catalog(*, actor: int, campaign_id: int | None = None) -> list[tuple[str, str]]:
    """Named, operator-configured aliases. AdVideos.get requires supplied IDs."""
    from services.growth_yandex_campaigns import CampaignBlocked, normalized_video_id

    _require_creative_attachment(actor)
    try:
        entries = json.loads(os.getenv("GROWTH_YANDEX_VIDEO_CATALOG_JSON", "") or "[]")
        if not isinstance(entries, list) or len(entries) > 10:
            raise ValueError
        result: list[tuple[str, str]] = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ValueError
            label = " ".join(entry["name"].split())
            video_id = normalized_video_id(entry.get("id"))
            if not 1 <= len(label) <= 70 or any(video_id == old_id for old_id, _ in result):
                raise ValueError
            result.append((video_id, label))
    except ValueError as exc:
        raise CampaignBlocked("Список видео настроен неверно. Сообщите администратору.") from exc
    if campaign_id is not None:
        adapter = _campaign_adapter()
        adapter.require_target(campaign_id)
        uploaded = []
        from services.metrotherapy_visual_creatives import require_current_image_price
        for evidence, payload, request_id in _verified_video_uploads(adapter.account):
            if evidence["campaign_id"] != campaign_id:
                continue
            try:
                require_current_image_price(payload.get("rendered_video"), media="видео")
            except ValueError:
                continue
            if evidence["video_id"] not in {vid for vid, _ in uploaded}:
                uploaded.append((evidence["video_id"], f"Видео студии · заявка #{request_id}"))
        result = uploaded + [(vid, label) for vid, label in result if vid not in {item[0] for item in uploaded}]
    return result[:10]


def _required_monthly_threshold(action: str, payload: dict[str, Any], raw_threshold: str) -> int | None:
    from services.growth_yandex_campaigns import CampaignBlocked, bounded_int

    if action not in {"campaign_launch", "campaign_resume", "budget_change"}:
        return None
    if action == "budget_change" and bounded_int(payload.get("weekly_budget_minor")) <= bounded_int(payload.get("previous_weekly_minor")):
        return None
    if not raw_threshold:
        try:
            policy = current_budget_policy(connection_factory=db)
        except BudgetAdmissionBlocked as exc:
            raise CampaignBlocked("Месячный порог расходов не настроен. Запуск, возобновление и повышение бюджета заблокированы; остановка и снижение доступны.") from exc
        # A calendar month spans at most six weeks. This conservative monitor
        # is not an allowance: the weekly policy, reservations and execution
        # approval remain independent and mandatory before every write.
        return policy.monthly_limit_minor or policy.weekly_limit_minor * 6
    try:
        return bounded_int(raw_threshold)
    except CampaignBlocked as exc:
        raise CampaignBlocked("Некорректный месячный порог. Повышение расходов заблокировано.") from exc


def create_campaign_change(
    *, action: str, campaign_id: int, actor: int,
    previous_weekly_minor: int = 0, weekly_budget_minor: int = 0, submission_id: str = "",
    ad_draft: dict[str, Any] | None = None, reviewed_copy: dict[str, Any] | None = None,
    draft_name: str = "", start_date: str = "", ad_id: int = 0, creative_job_id: str = "",
    reviewed_moderation: dict[str, Any] | None = None, video_id: str | None = None,
    reviewed_preparation: dict[str, Any] | None = None, reviewed_control: dict[str, Any] | None = None, reviewed_video: dict[str, Any] | None = None,
    reviewed_image: dict[str, Any] | None = None, rendered_image: dict[str, Any] | None = None,
    rendered_video: dict[str, Any] | None = None,
    draft_idea: dict[str, Any] | None = None, placement: str | None = None, bid_ceiling_minor: int | None = None,
) -> dict[str, Any]:
    """Record an immutable intent; never mutates the advertising provider."""
    from uuid import uuid4

    from services.growth_yandex_campaigns import CampaignBlocked, bounded_int, placement_payload

    require_campaign_operator(actor, action)
    if action != "campaign_create" and (placement is not None or bid_ceiling_minor is not None):
        raise CampaignBlocked("Размещение и максимум за клик задаются только при создании черновика.")
    if rendered_video is not None and action != "creative_upload_video":
        raise CampaignBlocked("Макет видео согласуется отдельной заявкой на загрузку.")
    if draft_idea is not None and action != "campaign_create":
        raise CampaignBlocked("Идею можно сохранить только при создании черновика.")
    adapter = _campaign_adapter()
    if action != "campaign_create":
        campaign_id = bounded_int(campaign_id)
        adapter.require_target(campaign_id)
    payload: dict[str, Any] = {
        "intent": "direct_campaign_weekly_v2", "account": adapter.account, "risk": "high",
        "submission": f"{actor}:{submission_id or uuid4().hex}",
    }
    if action == "campaign_create":
        payload.update(adapter.validate_draft(draft_name, start_date, weekly_budget_minor,
                                              placement=placement, bid_ceiling_minor=bid_ceiling_minor))
        if draft_idea is not None:
            from services.ai_copywriter import validate_direct_ad_idea

            idea = validate_direct_ad_idea(draft_idea)
            if idea["name"] != payload["draft_name"]:
                raise CampaignBlocked("Название изменилось после выбора идеи. Подготовьте черновик заново.")
            payload.update({f"brief_{key}": idea[key] for key in _DRAFT_BRIEF_FIELDS})
        campaign_id = 0
    elif action == "ad_draft_prepare":
        cap = bounded_int(weekly_budget_minor)
        details = preview_ad_draft_copy(**ad_draft) if ad_draft else None
        if reviewed_copy is not None and details != reviewed_copy:
            raise CampaignBlocked("Тариф в тексте изменился. Проверьте обновлённый предпросмотр.")
        if details is None or not details["bid_minor"] <= cap <= min(adapter.max_weekly_minor, 10**12):
            raise CampaignBlocked("Ставка или недельный лимит вне разрешённого диапазона.")
        if reviewed_preparation is not None and (
            reviewed_preparation.get("weekly_budget_minor") != cap
            or adapter.preparation_candidate(campaign_id) != reviewed_preparation
        ):
            raise CampaignBlocked("Черновик, бюджет или страница изменились. Подготовьте заявку заново.")
        binding = placement_payload(reviewed_preparation or {})
        _require_network_origin(adapter.account, campaign_id, binding)
        if binding and details.get("targeting_profile"):
            raise CampaignBlocked("Точный профиль применяется только к Поиску.")
        if binding and details["bid_minor"] != binding["bid_ceiling_minor"]:
            raise CampaignBlocked("Максимум за клик должен соответствовать согласованному черновику РСЯ.")
        payload.update(details, **binding, landing_url=adapter.preparation_landing(campaign_id, create=True), weekly_budget_minor=cap)
    elif action == "creative_upload_video":
        from services.metrotherapy_visual_creatives import read_metrotherapy_ad_video

        _require_creative_attachment(actor)
        if video_id is not None or rendered_image is not None or reviewed_image is not None:
            raise CampaignBlocked("Загрузка видео согласуется отдельно от прикрепления креатива.")
        payload["ad_id"] = bounded_int(ad_id)
        candidate = adapter.video_attachment_candidate(campaign_id)
        _require_network_origin(adapter.account, campaign_id, candidate)
        if candidate["ad_id"] != payload["ad_id"] or not isinstance(reviewed_video, dict):
            raise CampaignBlocked("Нужно заново открыть предпросмотр видео и черновика.")
        identity = sha256(read_metrotherapy_ad_video(job_id=creative_job_id, staff_id=actor,
                                                    rendered_video=rendered_video)).hexdigest()
        if reviewed_video != {**candidate, "creative_sha256": identity} or (
            rendered_video is not None and rendered_video.get("sha256") != identity
        ):
            raise CampaignBlocked("Видео или черновик изменились после предпросмотра.")
        _ensure_video_not_uploaded(adapter.account, campaign_id, payload["ad_id"], identity)
        payload.update(creative_job_id=creative_job_id, creative_sha256=identity, **placement_payload(candidate),
                       **({"rendered_video": rendered_video} if rendered_video is not None else {}))
    elif action == "creative_attach":
        from services.metrotherapy_visual_creatives import read_metrotherapy_ad_image

        policy = current_apply_policy()
        if not policy.allow_creative_rotate or policy.kill_switch_enabled:
            raise CampaignBlocked("Прикрепление креативов отключено.")
        payload["ad_id"] = bounded_int(ad_id)
        if video_id is not None:
            from services.growth_yandex_campaigns import normalized_video_id

            if creative_job_id or reviewed_image is not None or rendered_image is not None:
                raise CampaignBlocked("Изображение и видео согласуются отдельными заявками.")
            payload["video_id"] = normalized_video_id(video_id)
            adapter.require_ready_video(payload["video_id"])
            payload.update(_bound_uploaded_video(adapter.account, campaign_id, payload["ad_id"], payload["video_id"]))
            if reviewed_video is not None:
                _require_network_origin(adapter.account, campaign_id, reviewed_video)
                if placement_payload(reviewed_video) != placement_payload(payload):
                    raise CampaignBlocked("Для РСЯ требуется видео студии, загруженное в тот же согласованный черновик.")
            if reviewed_video is not None and (
                reviewed_video.get("ad_id") != payload["ad_id"] or adapter.video_attachment_candidate(campaign_id) != reviewed_video
            ):
                raise CampaignBlocked("Черновик или кабинет изменились. Откройте проверку заново.")
        else:
            source = {"rendered_image": rendered_image} if rendered_image is not None else {}
            identity = sha256(read_metrotherapy_ad_image(job_id=creative_job_id, staff_id=actor, **source)).hexdigest()
            if rendered_image is not None and (reviewed_image is None or identity != rendered_image.get("sha256")):
                raise CampaignBlocked("Снимок изображения изменился. Откройте готовый вариант заново.")
            if reviewed_image is not None:
                if reviewed_image.get("ad_id") != payload["ad_id"] or reviewed_image != {
                    **adapter.image_attachment_candidate(campaign_id), "creative_sha256": identity,
                }:
                    raise CampaignBlocked("Черновик или изображение изменились. Откройте проверку заново.")
                _require_creative_attachment(actor)
            payload.update(creative_job_id=creative_job_id, creative_sha256=identity, **source)
    elif action != "campaign_pause":
        before = bounded_int(previous_weekly_minor)
        after = bounded_int(weekly_budget_minor)
        if max(before, after) > 10**12 or after > adapter.max_weekly_minor:
            raise CampaignBlocked("Бюджет превышает разрешённый лимит.")
        if (action in {"campaign_resume", "campaign_launch"} and before != after) or (action == "budget_change" and before == after):
            raise CampaignBlocked("Суммы не соответствуют выбранному действию.")
        payload.update(previous_weekly_minor=before, weekly_budget_minor=after,
                       delta_minor=after - before, delta_pct=abs(after - before) * 100 / before)
    _required_monthly_threshold(action, payload, os.getenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "").strip())
    if reviewed_control is not None:
        _require_campaign_control(actor, action)
        actual = adapter.campaign_control_candidate(campaign_id, action)
        if reviewed_control != actual or actual.get("weekly_budget_minor") != payload.get("previous_weekly_minor"):
            raise CampaignBlocked("Кампания, бюджет или кабинет изменились. Откройте проверку заново.")
        binding = placement_payload(actual)
        _require_network_origin(adapter.account, campaign_id, binding)
        if binding and payload.get("weekly_budget_minor", 0) < binding["bid_ceiling_minor"]:
            raise CampaignBlocked("Недельный бюджет ниже согласованного максимума за клик.")
        payload.update(binding)
        evaluation = evaluate_apply_policy(action_type=action, payload=payload, requester_id=actor,
                                           approver_id=None, policy=current_apply_policy())
        if not evaluation["policy_passed"]:
            raise CampaignBlocked("Действие или сумма превышает ограничения политики.")
    if action == "campaign_launch":
        _require_moderation_policy()
        payload["ad_id"] = bounded_int(ad_id)
        if reviewed_moderation is not None and (
            reviewed_moderation.get("account") != adapter.account or reviewed_moderation.get("campaign_id") != campaign_id
            or reviewed_moderation.get("ad_id") != payload["ad_id"] or reviewed_moderation.get("weekly_budget_minor") != after
        ):
            raise CampaignBlocked("Кабинет, объявление или лимит изменились. Откройте проверку заново.")
        video_creative_id = _approved_video_creative(adapter.account, campaign_id, payload["ad_id"])
        snapshot = adapter.moderation_snapshot(campaign_id, payload["ad_id"], after,
                                               approved_video_creative_id=video_creative_id)
        _require_network_origin(adapter.account, campaign_id, snapshot)
        _check_moderation_prices(adapter.account, campaign_id, payload["ad_id"], snapshot)
        if reviewed_moderation is not None and reviewed_moderation.get("snapshot") != snapshot:
            raise CampaignBlocked("Черновик изменился после предпросмотра. Откройте проверку заново.")
        payload.update(snapshot)
        payload["moderation_review"] = "bound_v1"
    return create_apply_request(
        action_type=action, target_platform="yandex_direct", target_ref=str(campaign_id),
        payload=payload, requested_by=actor,
    )


def _authorized_campaign_execution(request: dict[str, Any], actor: int):
    from services.growth_apply_review import can_review_growth_apply
    from services.growth_yandex_campaigns import CampaignBlocked, bounded_int, placement_payload, direct_network_drafts_enabled

    action = str(request.get("action_type") or "")
    require_campaign_operator(actor, action)
    if commercial_explicit_write_block():
        raise CampaignBlocked("Коммерческие записи отключены общим режимом или аварийным ограничением.")
    if (
        not _env_bool("GROWTH_AD_EXECUTION_ENABLED", False)
        or request.get("status") != "approved"
        or request.get("decision_reason") not in {"telegram_two_step_approve", "native_vk_two_step_approve",
                                                     "native_max_two_step_approve", "native_telegram_two_step_approve"}
        or request.get("target_platform") != "yandex_direct"
        or not request.get("expires_at")
        or datetime.fromisoformat(request["expires_at"]) <= _utc_now()
    ):
        raise CampaignBlocked("Исполнение отключено, согласование отсутствует или истекло.")
    reviewer = int(request.get("decided_by") or 0)
    requester = int(request.get("requested_by") or 0)
    if reviewer <= 0 or requester <= 0 or reviewer == requester or not can_review_growth_apply(reviewer):
        raise CampaignBlocked("Нужно действующее согласование другого сотрудника.")
    payload = json.loads(request["payload_json"])
    if not isinstance(payload, dict) or payload.get("intent") != "direct_campaign_weekly_v2":
        raise CampaignBlocked("Старая заявка не привязана к рекламному кабинету.")
    if str(request.get("decision_reason")).startswith("native_"):
        safe_reduction_request_payload(request)
    if action == "campaign_pause" or (action == "budget_change" and
            type(payload.get("previous_weekly_minor")) is int and type(payload.get("weekly_budget_minor")) is int
            and payload["weekly_budget_minor"] < payload["previous_weekly_minor"]):
        # Revoking the requester after a review must stop a not-yet-dispatched write.
        require_campaign_operator(requester, action)
    if action == "campaign_launch" and payload.get("moderation_review") != "bound_v1":
        raise CampaignBlocked("Старая заявка не содержит согласованного снимка объявления.")
    # Revalidate the actual budget rather than trusting deltas from a record.
    if action == "budget_change":
        before = bounded_int(payload.get("previous_weekly_minor"))
        after = bounded_int(payload.get("weekly_budget_minor"))
        payload = {**payload, "delta_minor": after - before, "delta_pct": abs(after - before) * 100 / before}
    if not evaluate_apply_policy(
        action_type=action, payload=payload, requester_id=requester,
        approver_id=reviewer, policy=current_apply_policy(), target_platform=str(request["target_platform"]),
    )["policy_passed"]:
        raise CampaignBlocked("Действующие ограничения не разрешают исполнение.")
    adapter = _campaign_adapter()
    if payload.get("account") != adapter.account:
        raise CampaignBlocked("Рекламный кабинет изменился после согласования.")
    if action == "campaign_create":
        if request.get("target_ref") != "0":
            raise CampaignBlocked("Черновик не может заменять существующую кампанию.")
        adapter.validate_draft(payload.get("draft_name"), payload.get("start_date"), payload.get("weekly_budget_minor"), **placement_payload(payload))
        campaign_id = 0
    else:
        campaign_id = bounded_int(request["target_ref"])
        adapter.require_target(campaign_id)
        if placement_payload(payload):
            if not direct_network_drafts_enabled():
                raise CampaignBlocked("Управление кампаниями РСЯ отключено.")
            _require_network_origin(adapter.account, campaign_id, payload)
        if action == "creative_upload_video":
            from services.metrotherapy_visual_creatives import require_current_image_price

            try:
                require_current_image_price(payload.get("rendered_video"), media="видео")
            except ValueError as exc:
                raise CampaignBlocked(str(exc)) from exc
            if not isinstance(payload.get("creative_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", payload["creative_sha256"]):
                raise CampaignBlocked("Не подтверждён снимок видео.")
            _ensure_video_not_uploaded(adapter.account, campaign_id, bounded_int(payload.get("ad_id")), payload["creative_sha256"])
        if action == "creative_attach":
            _require_current_render_price(payload.get("rendered_image"))
            if payload.get("video_id"):
                bound = _bound_uploaded_video(adapter.account, campaign_id, bounded_int(payload.get("ad_id")), payload["video_id"])
                expected = {key: payload[key] for key in ("uploaded_video_request_id", "creative_sha256", "rendered_video", "placement", "bid_ceiling_minor") if key in payload}
                if bound != expected:
                    raise CampaignBlocked("Данные согласованной загрузки видео изменились.")
        if action == "campaign_launch":
            _check_moderation_prices(adapter.account, campaign_id, bounded_int(payload.get("ad_id")), payload)
        if action == "ad_draft_prepare":
            _check_prepared_copy_price(payload)
            if payload.get("landing_url") != adapter.preparation_landing(campaign_id):
                raise CampaignBlocked("Страница объявления изменилась после согласования.")
    return adapter, campaign_id, payload


def preview_campaign_execution(*, request_id: int, actor: int) -> dict[str, Any]:
    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            raise GrowthApplyGatewayUnavailable("Не применена миграция исполнения рекламы.")
        request = _rowdict(conn.execute(
            "SELECT * FROM growth_apply_requests WHERE id=?", (request_id,),
        ).fetchone())
        if conn.execute(
            "SELECT request_id FROM growth_apply_executions WHERE request_id=?", (request_id,),
        ).fetchone():
            raise ValueError("Заявка уже исполнялась. Проверьте статус в списке.")
    if not request:
        raise ValueError("Заявка не найдена.")
    adapter, campaign_id, payload = _authorized_campaign_execution(request, actor)
    from services.growth_yandex_campaigns import placement_payload
    return {"account": adapter.account, "campaign_id": campaign_id, "action": request["action_type"], **placement_payload(payload),
            "previous_weekly_minor": payload.get("previous_weekly_minor"),
            "weekly_budget_minor": payload.get("weekly_budget_minor"),
            "draft_name": payload.get("draft_name"), "start_date": payload.get("start_date"),
            "ad_id": payload.get("ad_id"), "creative_job_id": payload.get("creative_job_id"),
            "video_id": payload.get("video_id"), "rendered_image": payload.get("rendered_image"),
            "rendered_video": payload.get("rendered_video"),
            "ad_draft": payload if request["action_type"] in {"ad_draft_prepare", "campaign_launch"} else None}


def _global_spend_settings() -> tuple[str, ...]:
    return tuple(os.getenv(name, "").strip() for name in (
        "GROWTH_MONTHLY_BUDGET_MINOR", "GROWTH_DAILY_BUDGET_MINOR",
        "GROWTH_VK_ADS_ENABLED", "GROWTH_VK_ADS_WRITES_ENABLED", "GROWTH_VK_ADS_ACCESS_TOKEN", "GROWTH_VK_ADS_ACCOUNT_ID",
        "GROWTH_VK_ADS_OAUTH_TOKEN_FILE",
        "VISUAL_CREATIVE_ENABLED", "VISUAL_GATEWAY_URL", "VISUAL_GATEWAY_TOKEN",
        "GROWTH_TELEGRAM_ADS_ENABLED", "GROWTH_TELEGRAM_ADS_WRITES_ENABLED",
    ))


def _global_spend_limits(policy: Any = None) -> tuple[int, int] | None:
    from services.growth_yandex_campaigns import CampaignBlocked, bounded_int

    monthly, daily, *_ = _global_spend_settings()
    if policy is None:
        try:
            policy = current_budget_policy(connection_factory=db)
        except BudgetAdmissionBlocked:
            policy = None
    if policy is not None:
        # Weekly limit is the common authority. Legacy day/month settings, if
        # supplied, can only narrow it; monthly monitor remains independent.
        caps = (min(bounded_int(monthly) if monthly else 10**12, policy.monthly_limit_minor or 10**12),
                min(bounded_int(daily) if daily else policy.weekly_limit_minor, policy.weekly_limit_minor,
                    getattr(policy, "daily_limit_minor", None) or policy.weekly_limit_minor))
        if unverified_provider_sources():
            raise CampaignBlocked("Обязательства других рекламных или визуальных провайдеров не подтверждены.")
        return caps
    if not monthly and not daily:
        if global_budget_required():
            raise CampaignBlocked("Нужны общий месячный и дневной лимиты. Повышение расходов заблокировано.")
        # Synthetic legacy test only, not a cross-provider claim.
        return None
    caps = (bounded_int(monthly), bounded_int(daily))
    if unverified_provider_sources():
        raise CampaignBlocked("Обязательства других рекламных или визуальных провайдеров не подтверждены. Повышение расходов заблокировано.")
    return caps


def _require_no_other_budget_execution(*, request_id: int, account: str) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked, bounded_int

    prefix = f"yandex_direct:{account}:"
    with db() as conn:
        rows = conn.execute(
            """SELECT r.action_type, r.payload_json FROM growth_apply_executions e
               JOIN growth_apply_requests r ON r.id=e.request_id
               WHERE e.request_id<>? AND (? OR substr(e.target_key, 1, ?)=?)
                 AND e.status IN ('claimed', 'unknown')
                 AND r.action_type IN ('campaign_launch', 'campaign_resume', 'budget_change')""",
            (request_id, bool(_global_spend_limits()), len(prefix), prefix),
        ).fetchall()
    for row in rows:
        if row["action_type"] == "budget_change":
            try:
                payload = json.loads(row["payload_json"])
                if (isinstance(payload, dict)
                        and bounded_int(payload.get("weekly_budget_minor")) <= bounded_int(payload.get("previous_weekly_minor"))):
                    continue
            except (TypeError, ValueError):
                pass  # An unreadable claim is not proof of a reduction.
        raise CampaignBlocked("В кабинете уже есть неподтверждённое повышение расходов. Сначала завершите сверку.")


def _check_monthly_spend_before_write(
    action: str, payload: dict[str, Any], adapter: Any, raw_threshold: str, *, request_id: int, campaign_id: int,
) -> SpendEnvelope | None:
    """Read current whole-account exposure; later atomically reserve before the write."""
    from zoneinfo import ZoneInfo
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, bounded_int, monthly_spend_envelope

    threshold = _required_monthly_threshold(action, payload, raw_threshold)
    if threshold is None:
        return None
    policy = None
    try:
        policy = current_budget_policy(connection_factory=db)
    except BudgetAdmissionBlocked as exc:
        if global_budget_required():
            raise CampaignBlocked(str(exc)) from exc
    if policy is not None and policy.emergency_stop:
        raise CampaignBlocked("Включена аварийная остановка рекламы.")
    global_caps = _global_spend_limits(policy)
    budget = bounded_int(payload.get("weekly_budget_minor"))
    # All operations already hold their existing durable campaign claim.
    # Check before reading the provider: two different campaigns may not
    # both spend the same headroom while their results are still uncertain.
    _require_no_other_budget_execution(request_id=request_id, account=adapter.account)
    observed_at = _utc_now()
    checked_day = observed_at.astimezone(ZoneInfo("Europe/Moscow")).date()
    # Read through today, rather than only the finished days shown in the reporting screen.
    try:
        recorded, expected, other_limits = adapter.monthly_spend_admission(campaign_id, checked_day.replace(day=1), checked_day)
    except (CampaignBlocked, CampaignUnconfirmed) as exc:
        raise CampaignBlocked("Месячный расход или лимиты кампаний Директа не подтверждены. Повышение расходов заблокировано.") from exc
    if (not expected or set(recorded) != set(expected)
            or any(type(value) is not int or value < 0 for value in recorded.values())):
        raise CampaignBlocked("Не все кампании есть в отчёте. Повышение расходов заблокировано.")
    envelope = monthly_spend_envelope(today=checked_day, spent_minor=sum(recorded.values()),
                                     net_weekly_minor=budget, other_net_weekly_minor=other_limits)
    if envelope.required_minor > threshold:
        raise CampaignBlocked("Месячного порога не хватает на согласованный лимит с учётом других кампаний, НДС и всех недель месяца.")
    day_recorded: dict[int, int] | None = None
    week_recorded = None
    week_commitments = None
    week_required = None
    week = None
    weekly_digest = None
    if policy is not None:
        from datetime import date

        week = week_start(observed_at)
        try:
            week_recorded, active_limits = adapter.weekly_budget_admission(campaign_id, date.fromisoformat(week), checked_day)
        except (CampaignBlocked, CampaignUnconfirmed) as exc:
            raise CampaignBlocked("Недельный расход или лимиты не подтверждены.") from exc
        if (campaign_id not in expected or set(week_recorded) != set(expected) or not set(active_limits) <= set(expected)
                or any(type(n) is not int or n < 0 for n in (*week_recorded.values(), *active_limits.values()))):
            raise CampaignBlocked("Не подтверждён полный недельный расход.")
        gross_limits = {cid: (cap * 122 + 99) // 100 for cid, cap in active_limits.items()}
        current_commitments = sum(max(0, cap - week_recorded[cid]) for cid, cap in gross_limits.items())
        proposed = {**gross_limits, campaign_id: (budget * 122 + 99) // 100}
        week_commitments = sum(max(0, cap - week_recorded[cid]) for cid, cap in proposed.items())
        week_required = sum(week_recorded.values()) + week_commitments
        weekly_digest = sha256(stable_json({"expenses": week_recorded, "limits": active_limits,
                                            "proposed": proposed}).encode()).hexdigest()
        try:
            record_weekly_observation(account=adapter.account, observed_at=observed_at, confirmed_expenses_minor=sum(week_recorded.values()),
                                      active_commitments_minor=current_commitments, digest=weekly_digest,
                                      proposed_commitments_minor=week_commitments,
                                      campaign_exposures_minor={cid: amount + max(0, proposed.get(cid, 0) - amount)
                                                                for cid, amount in week_recorded.items()},
                                      credential_digest=budget_credential_digest(adapter.account, adapter.token), connection_factory=db)
        except BudgetAdmissionBlocked as exc:
            raise CampaignBlocked(str(exc)) from exc
        if week_required > policy.weekly_limit_minor:
            raise CampaignBlocked("Общего недельного бюджета с НДС не хватает на согласованные обязательства.")
    if global_caps is not None:
        global_monthly, global_daily = global_caps
        if envelope.required_minor > global_monthly:
            raise CampaignBlocked("Общий месячный резерв расходов исчерпан.")
        try:
            day_result, day_expected = adapter.monthly_spend(checked_day, checked_day, account_scope=True)
        except (CampaignBlocked, CampaignUnconfirmed) as exc:
            raise CampaignBlocked("Дневной расход не подтверждён.") from exc
        if not isinstance(day_result, dict) or day_expected != expected or set(day_result) != set(expected):
            raise CampaignBlocked("Не подтверждён полный дневной расход.")
        # No provider-side daily hard cap is assumed: the entire gross weekly
        # envelope could be consumed today. Unknown data can never become zero.
        if (any(type(value) is not int or value < 0 for value in day_result.values())
                or (week_recorded is not None and any(day_result[cid] > week_recorded[cid] for cid in expected))
                or sum(day_result.values()) + (week_commitments if week_commitments is not None else envelope.gross_weekly_minor) > global_daily):
            raise CampaignBlocked("Общего дневного резерва не хватает.")
        day_recorded = day_result
    _require_no_other_budget_execution(request_id=request_id, account=adapter.account)
    if _utc_now().astimezone(ZoneInfo("Europe/Moscow")).date() != checked_day:
        raise CampaignBlocked("Отчёт устарел во время проверки. Действие не выполнено.")
    return SpendEnvelope(
        provider="yandex_direct", account_digest=account_digest(adapter.account),
        scope="global" if global_caps is not None else "direct_only",
        observed_day=checked_day.isoformat(), observed_at=observed_at,
        month_spent_minor=sum(recorded.values()), day_spent_minor=sum(day_recorded.values()) if day_recorded is not None else None,
        month_required_minor=envelope.required_minor,
        day_required_minor=sum(day_recorded.values()) + (week_commitments if week_commitments is not None else envelope.gross_weekly_minor) if day_recorded is not None else None,
        weekly_gross_minor=envelope.gross_weekly_minor,
        month_cap_minor=min(threshold, global_caps[0]) if global_caps is not None else threshold,
        day_cap_minor=global_caps[1] if global_caps is not None else None,
        provider_evidence_digest=evidence_digest(recorded, day_recorded, other_limits, requested_weekly_minor=budget),
        policy_version=policy.version if policy is not None else None, week_start=week,
        week_spent_minor=sum(week_recorded.values()) if week_recorded is not None else None,
        week_commitments_minor=week_commitments, week_required_minor=week_required, week_evidence_digest=weekly_digest,
    )


def execute_campaign_change(*, request_id: int, actor: int) -> dict[str, Any]:
    """One explicit, durable attempt, separate from approval; never retry uncertain effects."""
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, CampaignReadbackUnconfirmed, bounded_int, placement_payload

    with db() as conn:
        ensure_schema(conn)
        if not table_exists(conn, "growth_apply_executions"):
            raise GrowthApplyGatewayUnavailable("Не применена миграция исполнения рекламы.")
        request = _rowdict(conn.execute(
            "SELECT * FROM growth_apply_requests WHERE id=?", (request_id,),
        ).fetchone())
    if not request:
        raise ValueError("Заявка не найдена.")
    adapter, campaign_id, payload = _authorized_campaign_execution(request, actor)
    target_key = f"yandex_direct:{adapter.account}:{campaign_id}"
    with db() as conn, tx(conn):
        claimed = conn.execute(
            """INSERT INTO growth_apply_executions(request_id, executor_id, target_key, status, claimed_at)
               VALUES (?, ?, ?, 'claimed', ?) ON CONFLICT DO NOTHING""",
            (request_id, actor, target_key, _utc_now().isoformat()),
        )
        if claimed.rowcount != 1:
            raise CampaignBlocked("Заявка уже исполнялась или кампания ждёт сверки. Повтора не будет.")
        _audit(conn, request_id=request_id, event_type="execution_claimed", actor_id=actor,
               before_status="approved", after_status="approved", details={})

    def authorize() -> None:
        with db() as conn:
            current = _rowdict(conn.execute("SELECT * FROM growth_apply_requests WHERE id=?", (request_id,)).fetchone())
        if current != request:
            raise CampaignBlocked("Данные заявки изменились. Нужно повторное согласование.")
        fresh, bound_id, _ = _authorized_campaign_execution(current, actor)
        if fresh != adapter or bound_id != campaign_id:
            raise CampaignBlocked("Настройки рекламного кабинета изменились во время проверки.")

    try:
        # Even a read against the provider needs a current, explicitly initiated claim.
        authorize()
        if request["action_type"] == "ad_draft_prepare":
            evidence = adapter.prepare_ad_draft(campaign_id, request_id, payload, authorize=authorize)
        elif request["action_type"] == "creative_upload_video":
            from services.metrotherapy_visual_creatives import read_metrotherapy_ad_video

            try:
                video = read_metrotherapy_ad_video(job_id=str(payload.get("creative_job_id") or ""),
                                                  staff_id=int(request["requested_by"]), rendered_video=payload.get("rendered_video"))
            except ValueError as exc:
                raise CampaignBlocked(str(exc)) from exc
            if sha256(video).hexdigest() != payload.get("creative_sha256"):
                raise CampaignBlocked("Видео изменилось после согласования. Нужна новая заявка.")

            def record_upload(observation: dict[str, Any]) -> None:
                with db() as conn, tx(conn):
                    recorded = conn.execute(
                        """UPDATE growth_apply_executions SET evidence_json=? WHERE request_id=?
                           AND status='claimed' AND executor_id=? AND evidence_json='{}'""",
                        (stable_json(observation), request_id, actor),
                    )
                    if recorded.rowcount != 1:
                        raise GrowthApplyGatewayUnavailable("Не подтверждена запись ID загруженного видео.")
                    _audit(conn, request_id=request_id, event_type="execution_video_upload_id", actor_id=actor,
                           before_status="approved", after_status="approved", details=observation)

            evidence = adapter.upload_draft_video(campaign_id, bounded_int(payload.get("ad_id")), video,
                                                 authorize=authorize, record_upload=record_upload, placement=placement_payload(payload))
        elif request["action_type"] == "creative_attach" and "video_id" in payload:
            evidence = adapter.attach_draft_video(campaign_id, bounded_int(payload.get("ad_id")), payload["video_id"],
                                                  authorize=authorize, placement=placement_payload(payload))
        elif request["action_type"] == "creative_attach":
            from services.metrotherapy_visual_creatives import read_metrotherapy_ad_image

            try:
                source = {"rendered_image": payload["rendered_image"]} if payload.get("rendered_image") is not None else {}
                image = read_metrotherapy_ad_image(job_id=str(payload.get("creative_job_id") or ""),
                                                  staff_id=int(request["requested_by"]), **source)
            except ValueError as exc:
                raise CampaignBlocked(str(exc)) from exc
            if sha256(image).hexdigest() != payload.get("creative_sha256"):
                raise CampaignBlocked("Изображение изменилось после согласования. Нужна новая заявка.")
            evidence = adapter.attach_draft_image(campaign_id, bounded_int(payload.get("ad_id")), image,
                                                  authorize=authorize)
        elif request["action_type"] == "campaign_create":
            evidence = adapter.create_draft(request_id, payload, authorize=authorize)
        else:
            def authorize_provider_write() -> None:
                authorize()
                month_threshold = os.getenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "").strip()
                global_snapshot = _global_spend_settings()
                envelope = _check_monthly_spend_before_write(
                    request["action_type"], payload, adapter, month_threshold, request_id=request_id, campaign_id=campaign_id,
                )
                if request["action_type"] == "campaign_resume":
                    _check_resume_tariffs(adapter, campaign_id, payload)
                elif payload.get("placement") == "network":
                    # The monthly account inventory/report may take seconds.
                    # Re-read the exact network intent after that external read,
                    # not only at the beginning of the execution attempt.
                    if request["action_type"] == "campaign_launch":
                        snapshot = adapter.moderation_snapshot(campaign_id, bounded_int(payload["ad_id"]),
                            bounded_int(payload["weekly_budget_minor"]), approved_video_creative_id=payload.get("video_creative_id"))
                        if any(payload.get(key) != value for key, value in snapshot.items()):
                            raise CampaignBlocked("Черновик РСЯ изменился при проверке расходов. Нужна новая заявка.")
                        _check_moderation_prices(adapter.account, campaign_id, bounded_int(payload["ad_id"]), snapshot)
                    elif request["action_type"] == "budget_change":
                        current = adapter.campaign_control_candidate(campaign_id, "budget_change")
                        if (current.get("weekly_budget_minor") != payload["previous_weekly_minor"]
                                or placement_payload(current) != placement_payload(payload)):
                            raise CampaignBlocked("Бюджет или размещение РСЯ изменились при проверке расходов.")
                authorize()
                if (_global_spend_settings() != global_snapshot
                        or os.getenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "").strip() != month_threshold):
                    raise CampaignBlocked("Месячный порог изменился во время проверки. Действие не выполнено.")
                if envelope is not None:
                    try:
                        reserve_execution(request_id=request_id, target_key=target_key, envelope=envelope, now=_utc_now(), connection_factory=db)
                    except BudgetAdmissionBlocked as exc:
                        raise CampaignBlocked(str(exc)) from exc
                    # A reservation is not approval; recheck unchanged configuration
                    # and the exact authorization immediately before dispatch.
                    authorize()
                    if envelope.policy_version is not None:
                        try:
                            assert_current_policy(envelope.policy_version, connection_factory=db)
                        except BudgetAdmissionBlocked as exc:
                            raise CampaignBlocked(str(exc)) from exc
                    if (_global_spend_settings() != global_snapshot
                            or os.getenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "").strip() != month_threshold):
                        raise CampaignBlocked("Лимиты изменились во время резервирования. Действие не выполнено.")

            evidence = adapter.execute(request["action_type"], campaign_id, payload, authorize=authorize_provider_write)
        status = "blocked" if evidence.get("video_upload_status") == "ERROR" else "verified"
    except (CampaignBlocked, PermissionError) as exc:
        status, evidence = "blocked", {"reason": str(exc)}
    except CampaignReadbackUnconfirmed as exc:
        status, evidence = "unknown", {"reason": str(exc), **exc.observation}
    except CampaignUnconfirmed as exc:
        status, evidence = "unknown", {"reason": str(exc)}
    except (GrowthApplyGatewayUnavailable, sqlite3.Error, OSError):
        log.exception("Campaign execution storage unavailable: request=%s", request_id)
        status, evidence = "unknown", {"reason": "Проверьте кабинет вручную. Повтора не будет."}

    if status == "verified" and request["action_type"] == "campaign_create":
        # A pending/unknown create still locks target 0. Only provider-confirmed
        # creation binds this execution and its request to the actual campaign.
        target_key = f"yandex_direct:{adapter.account}:{bounded_int(evidence['campaign_id'])}"
    with db() as conn, tx(conn):
        updated = conn.execute(
            """UPDATE growth_apply_executions SET status=?, evidence_json=?, finished_at=?, target_key=?
               WHERE request_id=? AND status='claimed' AND executor_id=?""",
            (status, stable_json(evidence), _utc_now().isoformat(), target_key, request_id, actor),
        )
        if updated.rowcount != 1:
            raise GrowthApplyGatewayUnavailable("Не подтверждена запись результата исполнения.")
        _audit(conn, request_id=request_id, event_type=f"execution_{status}", actor_id=actor,
               before_status="approved", after_status="approved", details=evidence)
    return {"status": status, **evidence}



CAMPAIGN_STATE_RECONCILIATION_ACTIONS = frozenset({"campaign_pause", "campaign_resume", "budget_change", "campaign_launch"})


def reconcile_campaign_change(*, request_id: int, actor: int) -> dict[str, Any]:
    """Record a fresh, matching provider state without repeating an uncertain write."""
    from services.admin import is_superadmin
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, bounded_int

    with db() as conn:
        if not table_exists(conn, "growth_apply_executions"):
            raise GrowthApplyGatewayUnavailable("Не применена миграция исполнения рекламы.")
        row = _rowdict(conn.execute(
            """SELECT r.action_type, r.target_platform, r.target_ref, r.payload_json,
                      e.target_key, e.status, e.evidence_json, e.claimed_at
               FROM growth_apply_requests r JOIN growth_apply_executions e ON e.request_id=r.id
               WHERE r.id=?""",
            (request_id,),
        ).fetchone())
    action = row.get("action_type")
    upload = _video_upload_identity(row.get("evidence_json", "")) if action == "creative_upload_video" else {}
    upload_recheck = bool(upload) and _upload_claim_can_recheck(row.get("status", ""), row.get("claimed_at", ""), upload)
    if (row.get("status") != "unknown" and not upload_recheck) or row.get("target_platform") != "yandex_direct":
        raise CampaignBlocked("Заявка не ожидает сверки. Повторного исполнения не будет.")
    require_campaign_operator(actor, action)
    payload = json.loads(row["payload_json"])
    attachment = _attachment_recovery_evidence(row["evidence_json"]) if action == "creative_attach" else {}
    same_ad = bool(attachment) and attachment.get("ad_id") == payload.get("ad_id")
    video_proof = (
        same_ad and type(attachment.get("video_creative_id")) is int
        and bool(payload.get("video_id")) and payload["video_id"] == attachment.get("video_id")
    )
    image_proof = (
        same_ad and isinstance(attachment.get("image_hash"), str) and not payload.get("video_id")
        and bool(payload.get("creative_job_id")) and bool(payload.get("creative_sha256"))
        and payload["creative_sha256"] == attachment.get("creative_sha256")
    )
    prepared = _prepared_ad_recovery_evidence(row["evidence_json"]) if action == "ad_draft_prepare" else {}
    created_id = _created_draft_recovery_id(row["evidence_json"]) if action == "campaign_create" else None
    lookup = action == "campaign_create" and created_id is None and _draft_lookup_available(row["evidence_json"])
    if lookup and not is_superadmin(actor):
        raise PermissionError("Поиск черновика по заявке доступен только владельцу.")
    if action not in CAMPAIGN_STATE_RECONCILIATION_ACTIONS and not (video_proof or image_proof or created_id or lookup or prepared or upload_recheck):
        raise CampaignBlocked("Для этой операции нужна ручная сверка в Директе.")
    adapter = _campaign_adapter()
    if action == "campaign_create":
        if row["target_ref"] != "0":
            raise CampaignBlocked("Заявка на создание не относится к существующей кампании.")
        campaign_id = 0
    else:
        campaign_id = bounded_int(row["target_ref"])
    if (
        payload.get("intent") != "direct_campaign_weekly_v2" or payload.get("account") != adapter.account
        or row["target_key"] != f"yandex_direct:{adapter.account}:{campaign_id}"
    ):
        raise CampaignBlocked("Кабинет или кампания не совпадают с заявкой.")
    if upload_recheck:
        if (upload["campaign_id"] != campaign_id or upload["ad_id"] != payload.get("ad_id")
                or upload["creative_sha256"] != payload.get("creative_sha256")):
            raise CampaignBlocked("Снимок загрузки видео не совпадает с заявкой.")
        evidence = adapter.reconcile_uploaded_video(campaign_id, upload["ad_id"], upload["video_id"], upload["creative_sha256"])
    elif created_id is not None:
        evidence = adapter.reconcile_created_draft(request_id, created_id, payload)
    elif lookup:
        def authorize_lookup() -> None:
            if not is_superadmin(actor):
                raise PermissionError("Поиск черновика по заявке доступен только владельцу.")
            if _campaign_adapter() != adapter:
                raise CampaignUnconfirmed("Настройки Директа изменились во время сверки.")

        evidence = adapter.find_created_draft(request_id, payload, authorize=authorize_lookup)
        created_id = bounded_int(evidence["campaign_id"])
    elif prepared:
        evidence = adapter.reconcile_prepared_ad(
            campaign_id, payload, group_id=prepared["prepared_group_id"], keyword_id=prepared["prepared_keyword_id"],
            ad_id=prepared.get("prepared_ad_id"),
        )
        try:
            _check_prepared_copy_price(payload)
        except CampaignBlocked:
            # The historical draft really exists. Record that fact, but the
            # current catalog must still be checked before any moderation.
            evidence["price_recheck_required"] = True
    elif video_proof:
        evidence = adapter.reconcile_draft_video(
            campaign_id, bounded_int(payload["ad_id"]), payload["video_id"], bounded_int(attachment["video_creative_id"]),
        )
    elif image_proof:
        evidence = adapter.reconcile_draft_image(
            campaign_id, bounded_int(payload["ad_id"]), attachment["image_hash"],
        )
    elif action == "campaign_launch":
        if payload.get("moderation_review") != "bound_v1":
            raise CampaignBlocked("Для этой заявки нет согласованной версии объявления.")
        evidence = adapter.reconcile_moderation(campaign_id, payload)
    else:
        evidence = adapter.reconcile_campaign_state(
            campaign_id,
            resumed=action == "campaign_resume",
            expected_weekly_minor=bounded_int(payload.get("weekly_budget_minor")) if action != "campaign_pause" else None,
            expected_placement={key: payload[key] for key in ("placement", "bid_ceiling_minor") if key in payload},
        )
    require_campaign_operator(actor, action)
    if lookup and not is_superadmin(actor):
        raise PermissionError("Доступ владельца изменился во время сверки.")
    if _campaign_adapter() != adapter:
        raise CampaignUnconfirmed("Настройки Директа изменились во время сверки.")
    evidence["observed_at"] = _utc_now().isoformat()
    target_key = (f"yandex_direct:{adapter.account}:{created_id}" if created_id
                  else row["target_key"])
    final_status = "blocked" if evidence.get("video_upload_status") == "ERROR" else "verified"
    with db() as conn, tx(conn):
        updated = conn.execute(
            """UPDATE growth_apply_executions SET status=?, evidence_json=?, target_key=?, finished_at=COALESCE(finished_at,?)
               WHERE request_id=? AND status=? AND evidence_json=? AND target_key=?""",
            (final_status, stable_json(evidence), target_key, _utc_now().isoformat(),
             request_id, row["status"], row["evidence_json"], row["target_key"]),
        )
        if updated.rowcount != 1:
            raise CampaignUnconfirmed("Статус заявки уже изменился. Откройте список заново.")
        _audit(conn, request_id=request_id, event_type="execution_reconciled", actor_id=actor,
               before_status="approved", after_status="approved", details=evidence)
    return evidence

# Configuration-only Metrika writes use the same immutable approval, execution
# claim and audit tables as Direct. Never send listener/conversion data here.
def _metrika_goal_request(request_id: int) -> dict[str, Any]:
    with db() as conn:
        ensure_schema(conn)
        if not table_exists(conn, "growth_apply_executions"):
            raise GrowthApplyGatewayUnavailable("growth_apply_executions_schema_not_migrated")
        result = _rowdict(conn.execute("SELECT * FROM growth_apply_requests WHERE id=?", (request_id,)).fetchone())
    if not result:
        raise ValueError("metrika_request_missing")
    return result


def _metrika_owned_plan(adapter):
    from services.growth_yandex_metrika import MetrikaBlocked

    plan = adapter.reconcile_goals(strict_mutation=True)
    if plan["counter_id"] != adapter.counter_id or not plan["owner_permission_verified"] or plan["counter_status"] != "active":
        raise MetrikaBlocked("metrika_owned_active_counter_required")
    return plan


def preview_metrika_goal_setup(*, actor: int) -> dict[str, Any]:
    from services.growth_yandex_metrika import YandexMetrika, MetrikaBlocked

    require_campaign_operator(actor, "metrika_goal_create")
    if current_apply_policy().kill_switch_enabled or commercial_explicit_write_block():
        raise MetrikaBlocked("metrika_goal_writes_disabled")
    adapter = YandexMetrika.from_env_for_goal_write()
    plan = _metrika_owned_plan(adapter)
    require_campaign_operator(actor, "metrika_goal_create")
    if adapter != YandexMetrika.from_env_for_goal_write():
        raise MetrikaBlocked("metrika_configuration_changed")
    return plan


def create_metrika_goal_request(*, actor: int, counter_id: int, code: str) -> dict[str, Any]:
    from services.growth_yandex_metrika import MetrikaBlocked

    plan = preview_metrika_goal_setup(actor=actor)
    if plan["counter_id"] != counter_id or plan["goals"].get(code, {}).get("status") != "missing":
        raise MetrikaBlocked("metrika_goal_not_missing_on_configured_counter")
    return create_apply_request(action_type="metrika_goal_create", target_platform="yandex_metrika",
                                target_ref=f"{counter_id}:{code}", requested_by=actor,
                                payload={"intent": "metrika_site_goal_v1", "counter_id": counter_id,
                                         "goal_code": code, "risk": "high"})


def _authorized_metrika(request: dict[str, Any], actor: int, *, recovery: bool = False):
    from services.growth_apply_review import can_review_growth_apply
    from services.growth_yandex_metrika import YandexMetrika, MetrikaBlocked

    require_campaign_operator(actor, "metrika_goal_create")
    requester = int(request.get("requested_by") or 0)
    reviewer = int(request.get("decided_by") or 0)
    require_campaign_operator(requester, "metrika_goal_create")
    policy = current_apply_policy()
    recorded_owner_approval = False
    if request.get("decision_reason") == "telegram_metrika_owner_two_step_approve":
        try:
            record = json.loads(request.get("policy_json") or "{}")
            recorded_evaluation = record.get("evaluation") if isinstance(record, dict) else None
            recorded_owner_approval = isinstance(recorded_evaluation, dict) and recorded_evaluation.get("metrika_owner_approval") is True
        except (TypeError, ValueError):
            pass  # Corrupt approval evidence never authorizes a write.
    owner_approval = bool(reviewer == requester == actor and metrika_owner_review_allowed(request, actor, policy=policy)
                          and recorded_owner_approval)
    distinct_approval = reviewer != requester and request.get("decision_reason") == "telegram_two_step_approve"
    if (request.get("action_type") != "metrika_goal_create"
            or request.get("target_platform") != "yandex_metrika"
            or request.get("status") != "approved"
            or not (distinct_approval or owner_approval)
            or requester <= 0 or reviewer <= 0 or not can_review_growth_apply(reviewer)
            or not request.get("expires_at")
            or (not recovery and datetime.fromisoformat(request["expires_at"]) <= _utc_now())):
        raise MetrikaBlocked("metrika_current_distinct_or_owner_approval_required")
    payload = json.loads(request["payload_json"])
    if not evaluate_apply_policy(action_type="metrika_goal_create", payload=payload, requester_id=requester,
                                 approver_id=reviewer, policy=policy, target_platform="yandex_metrika",
                                 metrika_owner_verified=owner_approval)["policy_passed"]:
        raise MetrikaBlocked("metrika_current_policy_blocked")
    ref = f"{payload['counter_id']}:{payload['goal_code']}"
    if request["target_ref"] != ref or request["request_key"] != action_request_key(
            action_type="metrika_goal_create", target_platform="yandex_metrika", target_ref=ref, payload=payload):
        raise MetrikaBlocked("metrika_request_binding_invalid")
    adapter = YandexMetrika.from_env_for_goal_write()
    if adapter.counter_id != payload["counter_id"]:
        raise MetrikaBlocked("metrika_counter_changed")
    return adapter, payload["goal_code"]


def _metrika_execution_row(request_id: int) -> dict[str, Any]:
    with db() as conn:
        return _rowdict(conn.execute("SELECT * FROM growth_apply_executions WHERE request_id=?", (request_id,)).fetchone())


def preview_metrika_goal_execution(*, request_id: int, actor: int) -> dict[str, Any]:
    request = _metrika_goal_request(request_id)
    if _metrika_execution_row(request_id):
        raise ValueError("metrika_already_attempted")
    adapter, code = _authorized_metrika(request, actor)
    plan = _metrika_owned_plan(adapter)
    if plan["goals"][code]["status"] == "conflict":
        raise ValueError("metrika_goal_conflict")
    if _authorized_metrika(_metrika_goal_request(request_id), actor) != (adapter, code):
        raise ValueError("metrika_configuration_changed")
    return {"counter_id": adapter.counter_id, "goal_code": code, **plan["goals"][code]}


def execute_metrika_goal(*, request_id: int, actor: int) -> dict[str, Any]:
    from services.growth_yandex_metrika import MetrikaUnavailable, MetrikaGoalUnknown, MetrikaBlocked

    request = _metrika_goal_request(request_id)
    adapter, code = _authorized_metrika(request, actor)
    target = f"yandex_metrika:{adapter.counter_id}:goal:{code}"
    with db() as conn, tx(conn):
        result = conn.execute("""INSERT INTO growth_apply_executions(request_id, executor_id, target_key, status, claimed_at)
                                  VALUES (?, ?, ?, 'claimed', ?) ON CONFLICT DO NOTHING""",
                              (request_id, actor, target, _utc_now().isoformat()))
        if result.rowcount != 1:
            raise MetrikaBlocked("metrika_goal_attempt_already_claimed")
        _audit(conn, request_id=request_id, event_type="execution_claimed", actor_id=actor,
               before_status="approved", after_status="approved", details={})
    evidence = {"counter_id": adapter.counter_id, "goal_code": code}
    dispatched = False

    def authorize():
        current = _metrika_goal_request(request_id)
        if current != request or _authorized_metrika(current, actor) != (adapter, code):
            raise MetrikaBlocked("metrika_authorization_changed")

    def record():
        nonlocal dispatched
        authorize()
        marker = {**evidence, "dispatch_recorded": True}
        with db() as conn, tx(conn):
            updated = conn.execute("""UPDATE growth_apply_executions SET evidence_json=? WHERE request_id=?
                                      AND status='claimed' AND executor_id=? AND evidence_json='{}'""",
                                   (stable_json(marker), request_id, actor))
            if updated.rowcount != 1:
                raise GrowthApplyGatewayUnavailable("metrika_dispatch_marker_unconfirmed")
            _audit(conn, request_id=request_id, event_type="execution_metrika_dispatch", actor_id=actor,
                   before_status="approved", after_status="approved", details=marker)
        dispatched = True
        evidence.update(marker)

    status = "blocked"
    try:
        authorize()
        actual = _metrika_owned_plan(adapter)["goals"][code]
        if actual["status"] == "conflict":
            raise MetrikaBlocked("metrika_goal_conflict")
        if actual["status"] == "verified":
            authorize()
            evidence.update(goal_id=actual["id"], already_present=True, independent_readback=True)
        else:
            goal_id = adapter._create_site_goal_once(code, authorize=authorize, record_dispatched=record)
            evidence["returned_goal_id"] = goal_id
            with db() as conn, tx(conn):
                updated = conn.execute("""UPDATE growth_apply_executions SET evidence_json=? WHERE request_id=?
                                          AND status='claimed' AND executor_id=?""", (stable_json(evidence), request_id, actor))
                if updated.rowcount != 1:
                    raise GrowthApplyGatewayUnavailable("metrika_returned_id_unconfirmed")
                _audit(conn, request_id=request_id, event_type="execution_metrika_returned_id", actor_id=actor,
                       before_status="approved", after_status="approved", details=evidence)
            authorize()
            actual = _metrika_owned_plan(adapter)["goals"][code]
            if actual != {"status": "verified", "id": goal_id}:
                raise MetrikaGoalUnknown("metrika_readback_mismatch")
            authorize()
            evidence.update(goal_id=goal_id, independent_readback=True)
        status = "verified"
    except (ValueError, PermissionError):
        status = "unknown" if dispatched else "blocked"
    except (MetrikaUnavailable, MetrikaGoalUnknown):
        status = "unknown" if dispatched else "blocked"
    except (GrowthApplyGatewayUnavailable, sqlite3.Error, OSError):
        status = "unknown" if dispatched else "blocked"
        log.warning("Metrika execution storage unavailable: request=%s", request_id)
    if status != "verified":
        evidence["reason"] = "metrika_requires_read_only_reconciliation" if dispatched else "metrika_pre_dispatch_blocked"
    with db() as conn, tx(conn):
        result = conn.execute("""UPDATE growth_apply_executions SET status=?, evidence_json=?, finished_at=?
                                  WHERE request_id=? AND status='claimed' AND executor_id=?""",
                              (status, stable_json(evidence), _utc_now().isoformat(), request_id, actor))
        if result.rowcount != 1:
            raise GrowthApplyGatewayUnavailable("metrika_result_unconfirmed")
        _audit(conn, request_id=request_id, event_type=f"execution_{status}", actor_id=actor,
               before_status="approved", after_status="approved", details=evidence)
    return {"status": status, **evidence}


def metrika_reconciliation_available(request_id: int, *, actor: int | None = None) -> bool:
    row = _metrika_execution_row(request_id)
    available = bool(row and (row["status"] == "unknown" or (row["status"] == "claimed"
                and datetime.fromisoformat(row["claimed_at"]) <= _utc_now() - timedelta(minutes=5))))
    if available and actor is not None:
        adapter, code = _authorized_metrika(_metrika_goal_request(request_id), actor, recovery=True)
        evidence = json.loads(row["evidence_json"])
        return (row["target_key"] == f"yandex_metrika:{adapter.counter_id}:goal:{code}" and evidence.get("dispatch_recorded") is True)
    return available


def reconcile_metrika_goal_execution(*, request_id: int, actor: int) -> dict[str, Any]:
    request = _metrika_goal_request(request_id)
    adapter, code = _authorized_metrika(request, actor, recovery=True)
    row = _metrika_execution_row(request_id)
    if not metrika_reconciliation_available(request_id):
        raise ValueError("metrika_no_uncertain_attempt")
    target = f"yandex_metrika:{adapter.counter_id}:goal:{code}"
    evidence = json.loads(row["evidence_json"])
    if row["target_key"] != target or evidence.get("dispatch_recorded") is not True:
        raise ValueError("metrika_no_verified_dispatch_marker")
    actual = _metrika_owned_plan(adapter)["goals"][code]
    if (_metrika_goal_request(request_id) != request
            or _authorized_metrika(request, actor, recovery=True) != (adapter, code)):
        raise ValueError("metrika_authorization_changed")
    if actual["status"] != "verified" or ("returned_goal_id" in evidence and evidence["returned_goal_id"] != actual["id"]):
        return {"status": "unknown", "reason": "metrika_exact_goal_not_confirmed"}
    evidence.update(goal_id=actual["id"], independent_readback=True, observed_exact=True)
    with db() as conn, tx(conn):
        updated = conn.execute("""UPDATE growth_apply_executions SET status='verified', evidence_json=?, finished_at=?
                                  WHERE request_id=? AND status=? AND evidence_json=? AND target_key=?""",
                               (stable_json(evidence), _utc_now().isoformat(), request_id, row["status"], row["evidence_json"], target))
        if updated.rowcount != 1:
            raise GrowthApplyGatewayUnavailable("metrika_reconciliation_raced")
        _audit(conn, request_id=request_id, event_type="execution_reconciled", actor_id=actor,
               before_status="approved", after_status="approved", details=evidence)
    return {"status": "verified", **evidence}
