# First-party Stars acquisition measurement

Telegram Stars v1 invoice payloads are deterministic for the same buyer, package and price, so they cannot identify the original campaign when a buyer opens another campaign before a payment is delivered. Their fulfilled purchases remain gross local conversion events without asserted campaign attribution.

New v2 invoices use an opaque unique invoice identity. Before either Telegram invoice transport exposes a payable invoice, the existing event store records the latest confirmed first-party Telegram consent, keyed by a SHA-256 reference of that invoice. No marketing reservation is written without current consent. The existing channel identity must still resolve to the same payment owner at issue and settlement; a relinked or ambiguous identity stays unattributed, without changing payment ownership. At successful fulfilment, the existing Conversion Hub validates the reservation and its original consent receipt for the same buyer and Telegram channel. It observes one gross conversion per existing payment idempotency key and does not send anything to an advertising provider. An absent, duplicate, erased or invalid reservation leaves the sale unattributed. No invoice or gift bearer token is included in analytics payloads. An explicit untracked entry (acq_none) after checkout resets the earlier acquisition consent for future attribution; later consent for a new trip does not restore the old invoice. Historical fulfilled conversion events remain historical.

## Release / rollback

1. Deploy code that **reads both v1 and v2** with `TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED` absent (default off). Payment and gift issuance remain v1. The parser accepts v2 independently of this flag.
2. Only after every possible rollback release accepts outstanding v2 invoices, and local end-to-end/required release acceptance is verified, an operator may explicitly set `TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED=1` for newly issued invoices. No paid API request is needed to validate synthetic acquisition evidence.
3. Disable the flag if attribution needs rollback: new invoices return to v1, previously issued v2 invoices still settle under the same payment owner. Never roll back past the dual-version reader after issuing v2 invoices, including long-lived Telegram invoice links.

The resulting conversion measurements remain local, historical gross purchases, not net sales or ROAS. Refunds do not delete the fulfilled-payment event; no external conversion postback is enabled.
