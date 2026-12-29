"""Owner-controlled local recommendation mode; provider/spend gates are separate."""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from psycopg import Error as PsycopgError

from services.db import db, tx

_KEY = "growth:recommendation_policy:v1"
_MODES = frozenset({"OFF", "ANALYTICS", "RECOMMEND"})


def _decode(raw: str | None) -> dict[str, Any]:
    if raw is None:
        # Preserve the already shipped local read-only recommendation mode.
        return {"mode": "RECOMMEND", "version": 0, "history": []}
    if not isinstance(raw, str):
        raise ValueError("invalid_growth_recommendation_policy")
    value = json.loads(raw)
    if (not isinstance(value, dict) or not isinstance(value.get("mode"), str) or value.get("mode") not in _MODES
            or type(value.get("version")) is not int or not 1 <= value["version"] < 2**63
            or not isinstance(value.get("history"), list) or not 1 <= len(value["history"]) <= 16):
        raise ValueError("invalid_growth_recommendation_policy")
    history = value["history"]
    first_version = value["version"] - len(history) + 1
    if first_version < 1:
        raise ValueError("invalid_growth_recommendation_history")
    for idx, item in enumerate(history):
        if (not isinstance(item, dict) or type(item.get("version")) is not int
                or item["version"] != first_version + idx or not isinstance(item.get("from"), str) or item.get("from") not in _MODES
                or not isinstance(item.get("to"), str) or item.get("to") not in _MODES or item["from"] == item["to"]
                or type(item.get("changed_by")) is not int or item["changed_by"] <= 0
                or type(item.get("changed_at")) is not int or item["changed_at"] < 0
                or (idx and history[idx-1]["to"] != item["from"])):
            raise ValueError("invalid_growth_recommendation_history")
    if history[-1]["to"] != value["mode"]:
        raise ValueError("invalid_growth_recommendation_history")
    return value


def _raw(conn: Any) -> str | None:
    row = conn.execute("SELECT value FROM engine_state WHERE key=?", (_KEY,)).fetchone()
    return row[0] if row is not None else None


def _public(value: dict[str, Any]) -> dict[str, Any]:
    return {"available": True, "mode": value["mode"], "version": value["version"]}


def read_policy(*, conn: Any = None) -> dict[str, Any]:
    unavailable = {"available": False, "mode": "OFF", "version": None}
    # Storage failures and invalid persisted policy are different boundaries.
    # Do not hide programming errors in the policy projection or DB adapter.
    try:
        if conn is not None:
            raw = _raw(conn)
        else:
            with db() as dbconn:
                raw = _raw(dbconn)
    except (sqlite3.Error, PsycopgError, OSError):
        return unavailable
    try:
        value = _decode(raw)
    except ValueError:
        return unavailable
    return _public(value)


def change_policy(actor: int, *, mode: str, expected_version: int) -> dict[str, Any]:
    from services.growth_funding_requests import _actor

    _actor(actor)
    if not isinstance(mode,str) or mode not in _MODES or type(expected_version) is not int or not 0 <= expected_version < 2**63-1:
        raise ValueError("invalid recommendation mode")
    with db() as conn, tx(conn):
        raw = _raw(conn)
        old = _decode(raw)
        if old["version"] != expected_version:
            raise ValueError("stale recommendation policy")
        _actor(actor)
        if old["mode"] == mode:
            return _public(old)
        now = int(time.time())
        version = expected_version+1
        value = {"mode": mode, "version": version,
                 "history": (old["history"]+[{"version": version,"from":old["mode"],"to":mode,
                                               "changed_by":actor,"changed_at":now}])[-16:]}
        encoded = json.dumps(value, sort_keys=True, separators=(",",":"))
        if raw is None:
            changed = conn.execute("INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO NOTHING",
                                   (_KEY,encoded,now)).rowcount
        else:
            changed = conn.execute("UPDATE engine_state SET value=?,updated_at=? WHERE key=? AND value=?",
                                   (encoded,now,_KEY,raw)).rowcount
        if changed != 1:
            raise ValueError("stale recommendation policy")
        _actor(actor)
        return _public(value)


def recommendations_allowed(policy: dict[str, Any]) -> bool:
    return policy.get("available") is True and policy.get("mode")=="RECOMMEND"


def format_policy(policy: dict[str, Any]) -> str:
    lines=["Режим коммерческого автопилота: "+str(policy["mode"])+".",
           "OFF — остановлены фоновые рекомендации; ANALYTICS — только данные; RECOMMEND — локальные советы.",
           "GUARDED_AUTO недоступен. Рекламные расходы, запуск и передача конверсий этим переключателем не разрешаются.",
           "Отдельные добровольные уведомления о бюджете и балансе не меняются."]
    if policy["available"]:
        lines.append(f"Версия: {policy['version']}. /adfunding autopilot-mode off|analytics|recommend {policy['version']}")
    else:
        lines.append("Состояние не подтверждено; рекомендации заблокированы.")
    return "\n".join(lines)
