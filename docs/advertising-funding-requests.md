# Advertising funding requests

The Growth owner records administrative requests to top up a third-party
advertising cabinet, not money. It does not charge, transfer, hold funds,
store cards, allocate spending budget, automatically increase weekly limits or
create a provider invoice. Customer subscription payment logic is unchanged.

## Current availability

Actual financial capabilities, exact cabinet ownership, currency and amount
bounds have not been independently proven for current Direct and VK cabinets.
The per-account capability boundary is fail-closed. It exposes an official
cabinet root for navigation only, not a payment link or an account-specific
payment method. MAX is a placement/destination, not a funding provider.
No real funding request is available until the existing provider adapter
supplies current, exact account-bound verified capabilities.

## Local owner contract

`prepare_funding_request` accepts a trusted platform administrator with existing
campaign budget permission, exact provider, account, integer minor amount,
supported currency and idempotency key. It returns an immutable request and a
time-limited confirmation token. The token digest, never the token, is stored.
Unconsumed previews may recover by repeating the identical idempotency key,
rotating only that confirmation. A changed amount, currency, account or provider
cannot reuse the key. Local confirmation expires after 15 minutes; the request
expires after 24 hours. An unresolved handoff after expiry stays in reconciliation,
never silently cancels payment or authorizes another request.

`confirm_funding_request` checks the same actor, exact fresh account capability
fingerprint and token before recording a manual cabinet handoff. Its HTTPS URL
is the exact official provider root, without a query, fragment, credentials or
redirect. The user must select the matching cabinet and pay the advertising
provider directly. The root is not an invoice or generated payment link.
`read_funding_request` revalidates current capabilities before revealing the
handoff URL again. History does not expose a stale link or raw confirmation token.
`cancel_funding_request` cancels only an unconfirmed local request.
`mark_funding_verification_pending` acknowledges a request for verification,
never a payment. `verify_funding_request` performs only a trusted provider
readback; current implementation returns no proof and therefore an unresolved
status. No repeated financial execution is attempted, even after timeout.

The future adapter readback must independently retrieve the exact provider
transaction linked by an official request/invoice reference, matching the
immutable request, cabinet, amount and currency with explicit credited status,
fresh observed time and nonfuture credited time after handoff. An increased
balance, browser return, administrator statement or same amount near the same
time is insufficient to identify a specific request. No currently implemented
provider offers that proof. A transaction digest is unique per provider/cabinet.
The amount and currency are never changed, and budget policy is never touched.

The local DB migration records request and transition history, serializes
concurrent admissions using the same existing engine-state lock pattern and
prevents a second unresolved request per cabinet. Test proofs use isolated
SQLite/PostgreSQL and synthetic account capabilities and provider evidence.
They do not demonstrate a real invoice, payment, cabinet balance, credit or
production user journey.
