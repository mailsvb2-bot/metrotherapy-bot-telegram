"""Distinct weekly utilization consent and durable alert evidence; shared outbox."""
from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_budget_notifications_v1"


def apply(conn):
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_notification_preference (
        account_digest TEXT NOT NULL, provider_account_id BIGINT NOT NULL CHECK(provider_account_id>0),
        version BIGINT NOT NULL CHECK(version>0), actor_id BIGINT NOT NULL CHECK(actor_id>0),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), platform TEXT, recipient_digest TEXT,
        credential_digest TEXT NOT NULL, identity_digest TEXT NOT NULL, source_digest TEXT NOT NULL, changed_at TEXT NOT NULL,
        PRIMARY KEY(account_digest,provider_account_id,version),
        CHECK ((enabled=0 AND platform IS NULL AND recipient_digest IS NULL)
            OR (enabled=1 AND platform IN ('telegram','vk','max') AND recipient_digest IS NOT NULL)))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_budget_warning_evidence (
        warning_id TEXT PRIMARY KEY, account_digest TEXT NOT NULL, provider_account_id BIGINT NOT NULL,
        actor_id BIGINT NOT NULL CHECK(actor_id>0), week_start TEXT NOT NULL, policy_version BIGINT NOT NULL CHECK(policy_version>0),
        notification_version BIGINT NOT NULL CHECK(notification_version>0), metric TEXT NOT NULL CHECK(metric IN ('spent','allocated')),
        band INTEGER NOT NULL CHECK(band IN (80,90,100)), observed_at TEXT NOT NULL, observation_digest TEXT NOT NULL,
        credential_digest TEXT NOT NULL, weekly_limit_minor BIGINT NOT NULL CHECK(weekly_limit_minor>0),
        confirmed_expenses_minor BIGINT NOT NULL CHECK(confirmed_expenses_minor>=0),
        active_commitments_minor BIGINT NOT NULL CHECK(active_commitments_minor>=0),
        dispatch_state TEXT NOT NULL DEFAULT 'NOT_ENQUEUED' CHECK(dispatch_state IN ('NOT_ENQUEUED','QUEUED','ATTEMPTING','ACCEPTED','UNKNOWN','BLOCKED')),
        dispatch_receipt_digest TEXT CHECK((dispatch_state='ACCEPTED' AND dispatch_receipt_digest IS NOT NULL) OR
            (dispatch_state!='ACCEPTED' AND dispatch_receipt_digest IS NULL)),
        UNIQUE(account_digest,provider_account_id,week_start,policy_version,metric,band),
        FOREIGN KEY(account_digest,provider_account_id,notification_version)
            REFERENCES growth_budget_notification_preference(account_digest,provider_account_id,version))""")
    mark_migration(conn, NAME)
