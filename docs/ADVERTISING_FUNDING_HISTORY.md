# Funding owner history and local readback

The existing funding-request owner remains authoritative. Its records are local operations, not money or an internal wallet. Provider-validated requests and local planning amounts are separate. A confirmed generic cabinet handoff is not a payment link or proof of credit.

In a private Telegram, linked VK or linked MAX staff chat:
- `/adfunding history` shows all owned request records, including expired and resolved ones. Follow the returned cursor to older pages.
- `/adfunding timeline REQUEST_ID` shows the exact owned lifecycle and safe recorded reasons, newest first. Follow its version cursor for older events.
- `/adfunding status REQUEST_ID` is the current local readback. A stale/expired cabinet handoff does not expose a URL; unresolved payment remains unresolved.
- `/adfunding attention` lists unresolved owner handoffs separately.
- The ordinary funding menu and its balance/forecast/VK summaries use the same active private owner disclosure boundary.

History is actor scoped; a request UUID or cursor belonging to another actor is not usable. Recorded request history may refer to a previously configured cabinet, not evidence that the cabinet remains current. No raw cabinet account identifier, OAuth token, confirmation token, external transaction identifier, generic cabinet URL or generated payment link appears in the history/timeline. The status route may show only an eligible current official cabinet URL; it is not a new provider payment operation.

If the owned versions/reasons/transitions/current proof are contradictory or incomplete, the history/status fails closed. Expiry is refreshed after acquiring the existing funding and provider-specific observation locks. The owner role and current active private identity are checked again before returning a report.

Direct / VK actual financial API support remains unverified: the built-in capability adapter does not authorize creation of an invoice, payment link, provider autopayment or transaction readback. A local plan can navigate to an official cabinet only after the existing explicit confirmation and a fresh exact observed identity. No credit is inferred from a balance difference or redirect. The history does not change the weekly advertising budget or authorize spend.
