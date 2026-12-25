"""Official Metrika reads and explicitly guarded neutral goal creation; no event sending."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

import requests

from services.growth_goal_mapping import SITE_GOALS, desired_site_goals
from services.growth_yandex_oauth import OAuthBlocked, load_yandex_oauth

_ORIGIN = "https://api-metrika.yandex.net"
# Aggregate, bounded reports only: no IDs, page URLs, free-text filters,
# user-level dimensions, or connection credentials in reports.
_METRIC_PATTERN = re.compile(r"ym:s:(visits|users|goal[1-9][0-9]{0,17}reaches)")
_ALLOWED_DIMENSIONS = frozenset({"ym:s:date", "ym:s:lastTrafficSource"})
_MAX_ATTEMPTS = 2
_COUNTER_PERMISSIONS = frozenset({"own", "view", "edit", "analyst", "view_access_filter", "analyst_access_filter"})


class MetrikaBlocked(ValueError):
    """Configuration or privacy policy denied the operation before transport."""


class MetrikaGoalUnknown(RuntimeError):
    """A dispatched goal operation lacks conclusive independent readback."""


class MetrikaUnavailable(RuntimeError):
    """Read evidence is unavailable or malformed."""


def _positive_id(value: Any) -> int:
    text = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,17}", text):
        raise MetrikaBlocked("metrika_invalid_id")
    return int(text)


def _enabled(value: str) -> bool:
    return value.strip().casefold() in {"1", "true"}


def metrika_configuration() -> dict[str, Any]:
    """Safe, configuration-only readiness; never implies OAuth verified."""
    enabled = _enabled(os.getenv("GROWTH_METRIKA_ENABLED", "0"))
    try:
        counter_id = _positive_id(os.getenv("GROWTH_METRIKA_COUNTER_ID", ""))
    except MetrikaBlocked:
        counter_id = None
    shared = bool(os.getenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", "").strip())
    token_present = bool(os.getenv("GROWTH_METRIKA_OAUTH_TOKEN", "").strip())
    if shared:
        try:
            token_present = load_yandex_oauth(refresh_if_expiring=False).read_allowed
        except OAuthBlocked:
            token_present = False
    return {
        "enabled": enabled, "counter_id": counter_id,
        "token_present": token_present, "shared_oauth": shared,
        "oauth_verified": False, "goal_writes_allowed": False, "conversion_upload_allowed": False,
    }


@dataclass(frozen=True)
class YandexMetrika:
    counter_id: int
    oauth_token: str = field(repr=False)
    transport: Callable[..., Any] = field(default=requests.get, repr=False, compare=False)
    write_transport: Callable[..., Any] | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_env_for_goal_write(cls) -> YandexMetrika:
        # Never refresh as a side effect of goal execution: current known
        # scope and expiry must already be sufficient.
        config = metrika_configuration()
        if not (config["enabled"] and config["counter_id"] and config["shared_oauth"]
                and _enabled(os.getenv("GROWTH_METRIKA_GOAL_WRITES_ENABLED", "0"))):
            raise MetrikaBlocked("metrika_goal_writes_disabled")
        try:
            credential = load_yandex_oauth(refresh_if_expiring=False)
        except OAuthBlocked:
            raise MetrikaBlocked("metrika_oauth_write_unverified") from None
        if not credential.write_lifecycle_ready or not {"metrika:read", "metrika:write"} <= set(credential.scopes):
            raise MetrikaBlocked("metrika_oauth_write_unverified")
        return cls(config["counter_id"], credential.access_token, transport=requests.get,
                   write_transport=requests.post)


    def __post_init__(self) -> None:
        _positive_id(self.counter_id)
        if not isinstance(self.counter_id, int) or isinstance(self.counter_id, bool):
            raise MetrikaBlocked("metrika_invalid_id")
        if not self.oauth_token or any(c.isspace() for c in self.oauth_token):
            raise MetrikaBlocked("metrika_invalid_token")

    @classmethod
    def from_env(cls, *, refresh_if_expiring: bool = True) -> YandexMetrika:
        config = metrika_configuration()
        if not config["enabled"] or config["counter_id"] is None or (not config["shared_oauth"] and not config["token_present"]):
            raise MetrikaBlocked("metrika_read_not_configured")
        if config["shared_oauth"]:
            try:
                credential = load_yandex_oauth(refresh_if_expiring=refresh_if_expiring)
            except OAuthBlocked:
                raise MetrikaBlocked("metrika_read_not_configured") from None
            if not credential.read_allowed:
                raise MetrikaBlocked("metrika_read_not_configured")
            return cls(counter_id=config["counter_id"], oauth_token=credential.access_token, transport=requests.get)
        return cls(counter_id=config["counter_id"], oauth_token=os.environ["GROWTH_METRIKA_OAUTH_TOKEN"].strip(),
                   transport=requests.get)

    @property
    def _counter(self) -> str:
        return f"/management/v1/counter/{self.counter_id}"

    def _read(self, path: str, **params: Any) -> dict[str, Any]:
        # Only private fixed endpoint construction is used by public methods.
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = self.transport(_ORIGIN + path, params=params,
                                          headers={"Authorization": f"OAuth {self.oauth_token}", "Accept": "application/json"},
                                          timeout=(3, 10), allow_redirects=False)
            except (requests.Timeout, requests.ConnectionError):
                if attempt + 1 == _MAX_ATTEMPTS:
                    raise MetrikaUnavailable("metrika_transport_unavailable") from None
                continue
            except requests.RequestException:
                raise MetrikaUnavailable("metrika_transport_unavailable") from None
            if response.status_code in {502, 503, 504} and attempt + 1 < _MAX_ATTEMPTS:
                continue
            if response.status_code != 200:
                # Quota, auth, redirects, explicit errors are not retried.
                raise MetrikaUnavailable(f"metrika_read_http_{int(response.status_code)}")
            try:
                body = response.json()
            except ValueError:
                raise MetrikaUnavailable("metrika_invalid_json") from None
            if not isinstance(body, dict) or body.get("errors"):
                raise MetrikaUnavailable("metrika_response_unverified")
            return body
        raise MetrikaUnavailable("metrika_read_unavailable")

    def get_counter(self) -> dict[str, Any]:
        counter = self._read(self._counter).get("counter")
        if not isinstance(counter, dict) or type(counter.get("id")) is not int or counter["id"] != self.counter_id:
            raise MetrikaUnavailable("metrika_counter_identity_unverified")
        status = counter.get("status")
        if status == "Deleted":
            raise MetrikaUnavailable("metrika_counter_deleted")
        permission = counter.get("permission")
        return {"counter_id": self.counter_id, "oauth_verified": True,
                "counter_status": "active" if status == "Active" else "unknown",
                "counter_permission": permission if isinstance(permission, str) and permission in _COUNTER_PERMISSIONS else "unknown",
                "owner_permission_verified": permission == "own"}

    def list_goals(self, *, strict_mutation: bool = False) -> list[dict[str, Any]]:
        rows = self._read(self._counter + "/goals", useDeleted="true").get("goals")
        if not isinstance(rows, list) or len(rows) > 10000:
            raise MetrikaUnavailable("metrika_goals_unverified")
        ids: set[int] = set()
        result = []
        for row in rows:
            if not isinstance(row, dict):
                raise MetrikaUnavailable("metrika_goal_unverified")
            try:
                goal_id = _positive_id(row.get("id"))
            except MetrikaBlocked:
                raise MetrikaUnavailable("metrika_goal_identity_unverified") from None
            if goal_id in ids or not isinstance(row.get("name"), str) or not isinstance(row.get("type"), str):
                raise MetrikaUnavailable("metrika_goal_inventory_ambiguous")
            ids.add(goal_id)
            # Do not expose unrelated goal names or conditions but detect if
            # any other named action already matches a desired event code.
            conditions = row.get("conditions")
            codes = []
            if isinstance(conditions, list):
                for condition in conditions:
                    if not isinstance(condition, dict):
                        if strict_mutation and row["type"] == "action":
                            codes.extend(SITE_GOALS)
                        continue
                    value, kind = condition.get("url"), condition.get("type")
                    if not isinstance(value, str):
                        if strict_mutation and row["type"] == "action":
                            codes.extend(SITE_GOALS)
                        continue
                    if value in SITE_GOALS:
                        codes.append(value)
                    # Other action goals can overlap the requested event.
                    # Never evaluate arbitrary provider-supplied regex.
                    if row["type"] == "action" and kind != "exact":
                        for code in SITE_GOALS:
                            if (kind == "contain" and value in code or kind == "start" and code.startswith(value)
                                    or kind == "regexp" or (strict_mutation and kind not in {"contain", "start", "exact"})):
                                if code != value:
                                    codes.append(code)
            # Official ActionGoalCondition specifies exact/contain/start/regexp, not action.
            # A matching archived, deleted, unknown, or non-exact condition is a conflict, never a new-goal permit.
            elif strict_mutation and row["type"] == "action":
                codes.extend(SITE_GOALS)
            if strict_mutation and row["type"] == "action" and conditions == []:
                codes.extend(SITE_GOALS)
            result.append({"id": goal_id, "name": row["name"] if row["name"] in SITE_GOALS else "",
                           "type": row["type"] if row["type"] == "action" else "other", "codes": codes,
                           "exact": row.get("status") == "Active" and isinstance(conditions, list)
                                    and len(conditions) == 1 and len(codes) == 1 and conditions[0].get("type") == "exact"})
        return result

    def reconcile_goals(self, desired_goals: Any = None, *, strict_mutation: bool = False,
                        authorize: Callable[[], None] | None = None) -> dict[str, Any]:
        if desired_goals is not None and (not isinstance(desired_goals, (list, tuple)) or tuple(desired_goals) != desired_site_goals()):
            raise MetrikaBlocked("metrika_goal_not_in_canonical_inventory")
        if authorize:
            authorize()
        counter = self.get_counter()
        if authorize:
            authorize()
        actual = self.list_goals(strict_mutation=strict_mutation)
        if authorize:
            authorize()
        plan = {}
        for goal in desired_site_goals():
            code = goal["name"]
            matching = [r for r in actual if code == r["name"] or code in r["codes"]]
            exact = [r for r in matching if r["type"] == "action" and r["exact"] and r["codes"] == [code]
                     and (not strict_mutation or r["name"] == code)]
            if len(matching) == 1 and len(exact) == 1:
                plan[code] = {"status": "verified", "id": exact[0]["id"]}
            elif matching:
                plan[code] = {"status": "conflict"}
            else:
                plan[code] = {"status": "missing"}
        return {**counter, "goals": plan, "writes_allowed": False}

    def get_report(self, query: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(query, dict) or set(query) - {"date1", "date2", "metrics", "dimensions"}:
            raise MetrikaBlocked("metrika_report_not_aggregate")
        try:
            begin = date.fromisoformat(query["date1"])
            end = date.fromisoformat(query["date2"])
        except (KeyError, TypeError, ValueError):
            raise MetrikaBlocked("metrika_report_invalid_dates") from None
        if not 0 <= (end - begin).days <= 93:
            raise MetrikaBlocked("metrika_report_period_out_of_bounds")
        metrics_value = query.get("metrics", "")
        dimension_value = query.get("dimensions", "")
        if not isinstance(metrics_value, str) or not isinstance(dimension_value, str):
            raise MetrikaBlocked("metrika_report_not_aggregate")
        metrics = metrics_value.split(",")
        dimensions = dimension_value.split(",") if dimension_value else []
        if not 1 <= len(metrics) <= 8 or any(not _METRIC_PATTERN.fullmatch(m) for m in metrics):
            raise MetrikaBlocked("metrika_report_metric_not_allowed")
        if len(dimensions) > 2 or any(d not in _ALLOWED_DIMENSIONS for d in dimensions):
            raise MetrikaBlocked("metrika_report_dimension_not_allowed")
        result = self._read("/stat/v1/data", ids=self.counter_id, **{**query, "date1": begin.isoformat(), "date2": end.isoformat()}, limit=100,
                            include_undefined="true", accuracy="high")
        totals, rows = result.get("totals"), result.get("data")
        if not isinstance(totals, list) or len(totals) != len(metrics) or not isinstance(rows, list) or len(rows) > 100:
            raise MetrikaUnavailable("metrika_report_response_unverified")
        def safe_numbers(values: Any) -> bool:
            import math
            return isinstance(values, list) and len(values) == len(metrics) and all(
                type(v) in {int, float} and 0 <= v <= 10**18 and math.isfinite(v) for v in values
            )
        if not safe_numbers(totals) or any(not isinstance(r, dict) or not safe_numbers(r.get("metrics")) for r in rows):
            raise MetrikaUnavailable("metrika_report_metrics_unverified")
        # No raw response/body, no arbitrary provider-supplied dimensions are
        # retained. Totals remain aggregate and sampled evidence is explicit.
        return {"counter_id": self.counter_id, "metrics": metrics, "totals": totals,
                "sampled": result.get("sampled") is not False, "rows_returned": len(rows),
                "provider_report_only": True, "conversion_delivery_confirmed": False}

    def get_upload_status(self, upload_id: Any) -> dict[str, Any]:
        expected = _positive_id(upload_id)
        row = self._read(f"{self._counter}/offline_conversions/uploading/{expected}").get("uploading")
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] != expected:
            raise MetrikaUnavailable("metrika_upload_identity_unverified")
        status = row.get("status")
        if not isinstance(status, str) or status not in {"PREPARED", "UPLOADED", "PROCESSED", "LINKAGE_FAILURE"}:
            raise MetrikaUnavailable("metrika_upload_status_unverified")
        # Provider-level batch processing is NOT proof that any specific
        # conversion was attributed; official docs warn of linkage discrepancies.
        return {"upload_id": expected, "provider_status": status, "individual_conversion_confirmed": False}

    def create_goal(self, goal: Any) -> None:
        # The public, unguarded primitive remains forbidden.
        raise MetrikaBlocked("metrika_goal_mutation_authority_unconfigured")

    def _create_site_goal_once(self, code: str, *, authorize: Callable[[], None],
                               record_dispatched: Callable[[], None]) -> int:
        goal = next((item for item in desired_site_goals() if item["name"] == code), None)
        if goal is None or self.write_transport is None:
            raise MetrikaBlocked("metrika_goal_mutation_authority_unconfigured")
        authorize()
        # A durable marker is committed BEFORE the single external attempt.
        # If it cannot be committed, no POST is permitted.
        record_dispatched()
        authorize()
        try:
            response = self.write_transport(
                _ORIGIN + self._counter + "/goals",
                json={"goal": goal},
                headers={"Authorization": f"OAuth {self.oauth_token}", "Accept": "application/json"},
                timeout=(3, 10), allow_redirects=False,
            )
            if response.status_code != 200:
                raise MetrikaGoalUnknown("metrika_goal_post_unconfirmed")
            body = response.json()
            if not isinstance(body, dict) or body.get("errors"):
                raise MetrikaGoalUnknown("metrika_goal_post_unconfirmed")
            row = body.get("goal")
            if not isinstance(row, dict):
                raise MetrikaGoalUnknown("metrika_goal_post_unconfirmed")
            if any(row.get(key) != value for key, value in goal.items()) or row.get("status") != "Active":
                raise MetrikaGoalUnknown("metrika_goal_post_identity_unconfirmed")
            goal_id = _positive_id(row.get("id"))
        except (OSError, TypeError, ValueError):
            # Requests exceptions derive from OSError.
            raise MetrikaGoalUnknown("metrika_goal_post_unconfirmed") from None
        return goal_id


    def update_goal(self, goal_id: Any, goal: Any) -> None:
        raise MetrikaBlocked("metrika_goal_mutation_authority_unconfigured")

    def upload_offline_conversions(self, batch: Any) -> None:
        raise MetrikaBlocked("metrika_conversion_privacy_review_required")
