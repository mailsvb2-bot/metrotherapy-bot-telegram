# Яндекс Метрика: проверяемое чтение, без отправки чувствительных данных

Existing `Growth Conversion Hub` is the canonical local projection; the existing
first-party measurement cohort is the authority for anonymous consented choices
and their account redemption. There is no separate commercial engine.

## Configuration (default disabled)

Use environment settings on a separately authorized deployment:
`GROWTH_METRIKA_ENABLED=1`, `GROWTH_METRIKA_COUNTER_ID=<counter id>`,
`GROWTH_METRIKA_OAUTH_TOKEN=<read-only OAuth token>`. The token should use the
least privileged Metrika read scope, `metrika:read`. Do not paste it into reports.
An environment flag alone does not establish access to a counter.

The explicit admin report uses HTTPS GET of the configured counter, exact
action-goal inventory and aggregate visits/users/reaches for verified site
goal IDs. It does not expose visitor identities or raw dimensions and sends
no user-level conversion. Reports use bounded complete-day ranges (max 93 days);
Yandex dates correspond to counter timezone. API read evidence is not
evidence that a site is instrumented correctly or an external conversion was
accepted. A goal list can be missing or ambiguous; there are no auto-writes.

Official API references:
- [Authorization](https://yandex.com/dev/metrika/en/intro/authorization)
- [Goal inventory](https://yandex.com/dev/metrika/en/management/openapi/goal/goals)
- [Action goal structure](https://yandex.com/dev/metrika/en/management/addgoal-example)
- [Statistics report](https://yandex.com/dev/metrika/en/stat/openapi/data)
- [Offline conversion upload status](https://yandex.com/dev/metrika/en/management/openapi/offline_conversions/findById_1)

## Local and external status

A consented start redeemed through the existing canonical account entry and
a real payable checkout event are projected by the existing event bridge.
The same per-event marker and stable business key prevent a replay from
creating a second local row, including after worker restart. Checkout events
are not sales and may represent multiple separate payable forms. Purchase
and gift evidence remains in the existing fulfillment owner. Payment kind is
local metadata; no synthetic subscription renewal is introduced.

Anonymous chooser rows remain in the canonical acquisition read model.
Historical consent at event time is not current consent: withdrawal continues
to exclude acquisition data from local recommendations and mature CSV. Audio,
mood, demo, program and other therapy-linked behavior stays internal.

The external delivery projection is **blocked**, not pending, and represents
only local previews. No provider API write, card or campaign action, offline
conversion upload, write queue or sender exists. Even separate consent is
insufficient by itself to permit marketing egress of health-associated
individual data: review provider policies and lawful basis, minimization,
counter/site authority and eligibility before implementing a sender. An
offline upload-status GET can read batch state, but even PROCESSED is not
proof of an individual attributed conversion.

Remaining: user-approved verified read-only OAuth/counter/site setup,
actual site goal instrumentation and acceptance, lawful provider-specific
eligibility review, and if a genuinely lawful event type is found, design
a durable no-duplicate delivery/reconciliation contract before external
submission. Don't turn on goal creation or offline conversion mutation just
by changing an environment variable.

## Guarded creation of neutral site goal definitions

The default remains read-only. For configuration-only writes, an operator needs
the protected shared OAuth file (known expiry outside refresh margin, explicitly
recorded `metrika:read metrika:write` scopes), active owned counter, the existing
Apply kill switch explicitly off, `GROWTH_METRIKA_GOAL_WRITES_ENABLED=1`, no
commercial global kill switch/observe-only policy, and explicit
`admin:growth:metrika:goals` permission (or superadmin). By default a distinct
current Guarded Apply reviewer must approve each missing goal. The separately
approved, opt-in `GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED=1` allows only the
immutable configured superadmin who requested an exact canonical neutral goal
to approve it themselves in a private chat, through the same one-time durable
review confirmation. The approval is recorded as owner-only, and the same
owner must still separately confirm execution using the existing private-message
nonce bound to actor, request and message. Current owner rights, policy and the
recorded approval are rechecked before execution and reconciliation. The switch
is off by default, does not rely on disabling the global distinct-review policy,
and never changes the rules for campaigns, budgets, creative uploads or user
conversion delivery.

The existing durable execution ledger claims each immutable counter/code,
records the dispatch marker before the single official
[addGoal POST](https://yandex.com/dev/metrika/en/management/openapi/goal/addGoal),
and independently verifies the same returned ID and exact action condition.
Existing exact goals are no-ops; overlapping/ambiguous/deleted goals are never
edited or deleted. A lost or ambiguous response is not retried. The review
screen offers read-only reconciliation; if exact readback is unavailable it
remains unresolved, and if an exact goal is found after a lost response it is
reported as observation, not proof of who created it. This creates only six
neutral definitions; no `reachGoal`, offline-conversion upload, identifier,
advertising campaign, or expenditure is authorized. Live creation and site
instrumentation are separate acceptance steps; synthetic provider tests are not
evidence of live creation.
