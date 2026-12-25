"""Additive local request/evidence metadata, never a financial ledger."""
from __future__ import annotations

import sqlite3

from services.migrations._helpers import mark_migration, migration_applied

NAME = "growth_funding_requests_v1"


def apply(conn: sqlite3.Connection) -> None:
    if migration_applied(conn, NAME):
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_funding_requests (
        request_id TEXT PRIMARY KEY, provider TEXT NOT NULL CHECK(provider IN ('yandex_direct','vk_ads')),
        advertising_account_id TEXT NOT NULL, amount_minor BIGINT NOT NULL CHECK(amount_minor>0),
        currency TEXT NOT NULL CHECK(length(currency)=3), requested_by BIGINT NOT NULL CHECK(requested_by>0),
        idempotency_key TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('created','validated','invoice_created','payment_link_created',
            'manual_provider_payment_required','awaiting_payment','verification_pending','credited',
            'expired','cancelled','failed','reconciliation_required')),
        capability_digest TEXT NOT NULL, confirmation_digest TEXT, confirmation_expires_at TEXT, manual_provider_url TEXT,
        confirmed_at TEXT, version BIGINT NOT NULL CHECK(version>0),
        external_transaction_digest TEXT, evidence_digest TEXT, credited_at TEXT,
        UNIQUE(requested_by,idempotency_key),
        UNIQUE(provider,advertising_account_id,external_transaction_digest),
        CHECK (status NOT IN ('validated') OR (confirmation_digest IS NOT NULL AND confirmation_expires_at IS NOT NULL)),
        CHECK (status NOT IN ('manual_provider_payment_required','awaiting_payment','verification_pending',
                 'reconciliation_required','credited','invoice_created','payment_link_created') OR confirmed_at IS NOT NULL),
        CHECK ((status='credited' AND external_transaction_digest IS NOT NULL AND evidence_digest IS NOT NULL
            AND credited_at IS NOT NULL) OR (status<>'credited' AND external_transaction_digest IS NULL
            AND evidence_digest IS NULL AND credited_at IS NULL)))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS growth_funding_request_history (
        request_id TEXT NOT NULL REFERENCES growth_funding_requests(request_id),
        version BIGINT NOT NULL, status TEXT NOT NULL, actor_id BIGINT NOT NULL,
        observed_at TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(request_id,version))""")
    conn.execute("""CREATE INDEX IF NOT EXISTS growth_funding_request_account_idx
        ON growth_funding_requests(provider,advertising_account_id,status)""")
    mark_migration(conn, NAME)
