# P0/P1 Remediation Status

This document is intentionally code-adjacent. It originated during an earlier
P0/P1 audit wave and preserves the decisions made in that patch set.

> Current-status note (2026-10-01): the historical follow-up proposals near the
> bottom are **not an authoritative current P0 backlog**. Several underlying
> contracts changed after this document was written. Current release truth comes
> from the production validators, release gates, active payment processors and
> runtime contracts in `main`.

## Closed by code

### Payment amount unit contract

- Added `services/payments/amounts.py` as the canonical conversion layer.
- Runtime contract: `plans.price` is rubles.
- Legacy kopeck rows remain handled by the one-time `price_rub_migration_v1` migration only.
- Runtime code must not use heuristics such as `price >= 50000 and price % 100 == 0` because that can corrupt legitimate high-ticket prices.

### Plan runtime price parsing

- Removed the runtime kopeck/ruble guessing heuristic from `services/plans.py`.
- `get_plan_by_id()` and related reads now return the stored ruble value directly.

### Production guardrail validator

- Added `services/validators/prod.py`.
- Production now has a validator-level contract for requiring:
  - `VALIDATOR_RELEASE_MODE=1`
  - `VALIDATOR_GUARDRAILS_STRICT=1`
- Emergency bypass exists only through explicit `ALLOW_UNGUARDED_PROD=1`.

### Payment processing state schema

- Added payment processing state columns in the canonical schema part:
  - `processing_status`
  - `granted_at_utc`
  - `side_effects_done_at_utc`
  - `notified_at_utc`
  - `processing_error`
- Added `idx_payments_processing_status`.

These fields are the base for a resumable payment processor/outbox, so duplicate
payment updates and crashes can be recovered without replaying grants incorrectly.

## Historical follow-up proposals from that patch set

The items below describe refactors that were deliberately not attempted in the
original patch. Read them together with the current-state notes; do not treat the
old wording as an instruction to reintroduce superseded architecture.

### Full single-writer conversion

**Current interpretation:** this is no longer a production P0 target. Production
storage is Postgres and the canonical DB adapter owns transaction/compatibility
boundaries there. `services/db_writer.py` explicitly disables the SQLite
single-writer queue in Postgres mode because Postgres is expected to handle
concurrent writes.

The single-writer queue remains a SQLite fallback mechanism. Direct
`sqlite3.connect()` use is separately constrained by
`services/storage_legacy_audit.py`, while handler-layer direct DB access is
guarded by `scripts/handler_db_boundary_audit.py`.

A future SQLite-only cleanup may still reduce direct transactional ownership, but
mass-converting production Postgres writes into one application writer would be a
different architecture and must not be inferred from this historical item.

### Job-based auto-audio delivery

**Current interpretation:** a per-user `auto_audio_pre_score` job model was not
adopted as the canonical runtime. The current implementation performs bounded bulk
candidate collection through `eligible_user_ids()`, avoiding the old per-user
entitlement N+1 query pattern, then processes due candidates with bounded workers.

Correctness is protected by explicit schedule consent, timezone/quiet-hours policy,
journey and PRE locks, final delivery markers, stale-session retirement and
cross-messenger regression coverage. Converting this to pure per-user due jobs is
therefore an optional scalability redesign, not unfinished P0 correctness work.
Any such redesign must preserve those contracts and prove parity before replacing
the current scheduler path.

### Resumable payment processor integration

**Current interpretation:** this wording predates the active Telegram Stars and
verified YooKassa payment processors. Telegram digital packages now use the Stars
processor in `services/payments/telegram_stars.py`: the successful-payment fact
is persisted before business validation, processing moves through durable states
such as `grant_pending`, `action_required` and `side_effects_done`, duplicate
charge delivery is idempotent, and failed grants remain visible for recovery.
Regression tests cover duplicate grants, invalid charged payloads and database
failure during grant.

VK/MAX/web checkout use the verified YooKassa reconciliation/retry surfaces. The
older `services/payments/hooks.successful_payment()` path remains compatibility
code for legacy non-XTR Telegram payment updates; it is not the canonical path for
new Telegram digital-package purchases.

Future payment changes should extend the active provider-specific state machines
rather than reviving the old proposal for one monolithic `successful_payment()`
processor.
