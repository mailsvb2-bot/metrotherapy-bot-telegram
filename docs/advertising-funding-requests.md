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

## Direct balance read-only capability (Live4)

The existing Direct OAuth/configuration owner now has a subordinate read-only
balance observer. It uses the official [AccountManagement Get contract](https://yandex.ru/dev/direct/doc/dg-v4/ru/live/AccountManagement_Get)
and [Live4 JSON protocol](https://yandex.ru/dev/direct/doc/dg-v4/ru/concepts/JSON):
a single POST with Action Get and exact configured advertiser login, no redirect,
no refresh or repeat, owner/credential recheck before and after the provider read.
Only one exact login and positive provider account ID, supported ISO currency
and exact decimal minor-unit value are accepted. This is not a v5 micro-unit
amount. Negative and zero balances are observations, not authorizations.
The complete response and private fields are never stored. Last exact
observation is scoped by a hash of the configured login and provider account ID.
A changed account ID permanently quarantines the prior observation pending an
owner review, rather than silently presenting the old cabinet funds.
The read-only observer exposes no credentials, login or account ID in its
operator result. Ordinary menu reads retrieve an explicitly historical snapshot;
only the separate owner probe reads the provider.

This tests the documented contract with synthetic HTTP responses, SQLite,
PostgreSQL and the existing owner/OAuth boundary. No live balance has been
observed by this change. A successful observed balance is never payment
confirmation, individual transaction evidence, spend authorization, fee/tax
calculation, or proof that invoice creation/autotopup is supported.
[Invoice contract](https://yandex.ru/dev/direct/doc/dg-v4/ru/live/AccountManagement_Invoice)
requires a separate financial token and unique operation number and is not
enabled or invoked. Funding capabilities remain unverified.

## Local Direct funding planning

An exact recent Live4 observation can establish the cabinet identity and its
observed currency without establishing provider funding capabilities. The
separate `/adfunding plan direct AMOUNT CURRENCY minor` command (RUB decimal
amounts also accepted without `minor`) records an owner-entered planning amount,
not a supported provider amount. `/adfunding plan-confirm ID TOKEN` consumes the
local confirmation and may reveal the exact generic official cabinet root.
The current account, observed currency, credential fingerprint, owner and
confirmation are rechecked under the existing locks. Historical observations
without the credential fingerprint cannot authorize this operation. The same
record cannot become a provider-validated request, invoice, credit or actual
payment verification; cancelling it cancels only the local plan. Budget and
customer purchase state are unaffected.

## Advisory and notification readiness

`/adfunding forecast` reads the existing Direct inventory and exact confirmed
spend by completed Moscow calendar day; no missing observations are imputed as
zero, and the total cabinet scope is not misrepresented as Metrotherapy-only
spend. `/adfunding policy` controls the local manual/recommendation threshold
using the current account and version. `/adfunding notify` binds opt-in to a
verified private owner identity (Telegram sender/chat or exact consumed VK/MAX
bridge proof). A warning is a deduplicated local episode. Its notification
readiness requires the same consent version, current owner and recipient,
current sealed account observation, recommendation policy and fresh evidence.
The existing messenger delivery pool accepts a typed independent funding warning
only when `GROWTH_FUNDING_WARNING_DELIVERY_ENABLED=1` and the owner has opted
in. One durable attempt per episode; an uncertain provider response or
abandoned claim is terminal UNKNOWN, never blindly retried. A verified provider
message reference proves acceptance, not delivery/read. No live transport
acceptance is claimed by synthetic tests. Automatic top-up remains disabled.

The existing commercial scheduler may perform a read-only Direct funding
check when both `GROWTH_FUNDING_MONITOR_ENABLED=1` and the delivery flag are
explicitly enabled, the recommendation policy and private notification consent
belong to the same current owner, and a sealed RUB cabinet identity still
matches the current credential. Default for both flags is off; exclusive
candidate mode hard-disables them. Before the first provider call a durable
UTC-hour claim is committed in engine_state. Concurrent/restarted schedulers
cannot make a second background check in the same hour. Authority is rechecked
on every provider read and inside the warning transaction; no payment,
campaign change, budget increase or automatic top-up is performed. A failed
or interrupted read is not retried until the next UTC hour. The existing
funding report shows the last attempt only for the same current binding;
historical check status is never the current balance or evidence of receipt.
Manual `/adfunding forecast` is unchanged and remains available to the
authorized owner.

The funding admin report is explicitly typed on native VK/MAX replies. The
native dispatcher must not convert its credit-card emoji into a subscriber
checkout or attach listener/audio actions. Native cabinets are offered only
as exact official navigation links; the owner and channel binding are checked
again before delivery. Report pagination preserves commands and UTF-16 limits
across Telegram, VK and MAX. These are isolated functional/transport tests;
production credentials, provider funding and real-device delivery remain
separate acceptance steps.

`/adfunding autopilot` gives the same private owner-only advisory through
Telegram, VK and MAX. It reads the canonical combined advertising budget
policy, confirmed expenses, existing commitments and unresolved reservations.
Unknown or inconsistent evidence, emergency stop and exhausted headroom
block new spend recommendations; the local headroom is never a cabinet cash
balance or permission to spend. The report shows only a sealed historical
Direct balance and never performs a provider refresh. The existing background
commercial cycle remains observe-only and requires confirmed local budget
headroom before reporting complete evidence for a new commercial action.

The same private advisory includes the existing Guarded Apply execution
summary and oldest unresolved request references. No provider references or
credentials are exposed. A confirmed provider state is not a commercial
outcome; existing authorized reconciliation routes remain unchanged.

Weekly budget observations now carry a one-way domain-separated binding to the
exact Direct account and credential used by the existing guarded provider
read. Older migration rows remain historical and are not backfilled. A changed
account, expired/unavailable credential, rotated token, or incomplete provider
coverage never presents old observations as current available budget. Owner
menus show historical numbers with their scope; only a fresh scope-bound
complete observation displays 80/90/100% spending and allocation bands. The
bands distinguish expended money from active commitments. They are read-only
signals, not a notification delivery, expenditure authorization or external
campaign stop. Actual additional alert types require separate consent and
idempotent delivery through the existing notification outbox.

### Weekly budget utilization alerts (separate consent)

`/adfunding budget-notify` displays the current private recipient, exact cabinet
and consent version. `on VERSION ACCOUNT_TAG` and `off VERSION ACCOUNT_TAG`
are accepted only through the authenticated Telegram, VK or MAX private command
adapter. VK/MAX require a retained consumed bridge from the canonical Telegram
owner. Existing low-balance consent does **not** authorize these alerts.

Both `GROWTH_BUDGET_WARNING_DELIVERY_ENABLED=1` and
`GROWTH_BUDGET_WARNING_MONITOR_ENABLED=1` must be explicitly configured. They
are off by default and hard disabled during an exclusive candidate. The existing
commercial scheduler claims a check once per UTC hour under the budget/account
locks. It reuses an eligible fresh whole-account weekly observation and recent
sealed account identity without a provider read; otherwise it obtains a strictly
read-only inventory and VAT-inclusive expense report up to the current Moscow
calendar day. Inventory is read again and must match exactly. Consent, verified
recipient, owner role, exact OAuth binding, policy and week are checked before
each provider read and again before recording local evidence. Unknown provider
liabilities, missing rows, ambiguous executions, stale evidence, or changed
credentials cannot produce a warning. A new consent may be needed after credential
rotation; no payment, campaign mutation, budget increase or automatic pause occurs.

80/90/100% are separate bands for confirmed expenses and expenses plus active
commitments. Only the highest newly crossed band per dimension is recorded;
lower bands are never backfilled. Exact cabinet/week/policy-version/dimension/band
uniqueness survives outbox pruning and recipient changes. The existing typed
`funding_warning` outbox transport recognizes a separate `budget-warning:` event
subtype. It reauthorizes immediately before egress, never redirects to another
channel, never sends arbitrary text, and never retries an uncertain attempt.
Provider acceptance is not evidence that the owner read the message. A newer
observation or policy, revoked consent or recipient, unverified portfolio, or
stale evidence blocks the queued warning. A new week or reviewed policy version
starts its own band sequence.
