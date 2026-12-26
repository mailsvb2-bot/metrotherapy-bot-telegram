"""Local owner preference and warning evidence, not a notification or payment ledger."""
from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_funding_warning_policy_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_funding_warning_policy (
        account_digest TEXT NOT NULL, provider_account_id BIGINT NOT NULL CHECK(provider_account_id>0),
        version BIGINT NOT NULL CHECK(version>0), mode TEXT NOT NULL CHECK(mode IN ('manual','recommend')),
        threshold_minor BIGINT CHECK(threshold_minor>0 AND threshold_minor<=1000000000000),
        changed_by BIGINT NOT NULL CHECK(changed_by>0), changed_at TEXT NOT NULL,
        PRIMARY KEY(account_digest,provider_account_id,version))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_funding_warning_evidence (
        warning_id TEXT PRIMARY KEY, account_digest TEXT NOT NULL, provider_account_id BIGINT NOT NULL,
        policy_version BIGINT NOT NULL, actor_id BIGINT NOT NULL CHECK(actor_id>0),
        observed_at TEXT NOT NULL, as_of TEXT NOT NULL, observation_digest TEXT NOT NULL,
        forecast_digest TEXT NOT NULL, reason TEXT NOT NULL CHECK(reason IN ('LOW_BALANCE','DEPLETION','LOW_BALANCE_AND_DEPLETION')),
        balance_minor BIGINT NOT NULL, daily_rate_minor BIGINT NOT NULL CHECK(daily_rate_minor>0),
        depletion_hours BIGINT NOT NULL CHECK(depletion_hours>=0),
        recommended_minor BIGINT NOT NULL CHECK(recommended_minor>=0),
        closed_at TEXT, close_reason TEXT CHECK(close_reason IN ('RECOVERED','POLICY_CHANGED')),
        resolution_digest TEXT,
        FOREIGN KEY(account_digest,provider_account_id,policy_version)
            REFERENCES growth_funding_warning_policy(account_digest,provider_account_id,version),
        CHECK ((closed_at IS NULL AND close_reason IS NULL AND resolution_digest IS NULL)
            OR (closed_at IS NOT NULL AND close_reason IS NOT NULL AND resolution_digest IS NOT NULL)))""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS growth_funding_one_warning_episode
        ON growth_funding_warning_evidence(account_digest,provider_account_id,policy_version)
        WHERE closed_at IS NULL""")
    mark_migration(conn, NAME)
