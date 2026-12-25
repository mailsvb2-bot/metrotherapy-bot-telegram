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
