# VK Ads API: P1 admission and verified-read boundary

The current Metrotherapy VK Ads owner remains deliberately blocked. This is
not the old VK community API and must not silently use that API as an
alternative advertising transport.

Evidence checked 2026-12-25:
- Official public documentation entry: https://ads.vk.com/doc/api
- Official authorization documentation location:
  https://ads.vk.ru/en/doc/api/info/Authorization
- The official content was not accessible through the available web research
  surface; no primary-source account identity, authorization, campaign list or
  reporting/pagination schema could be validated. The search results for new
  VK Ads methods were third-party mirrors, not accepted provider contracts.
- VK's own FSA announcement
  https://vk.company.ru/ru/press/releases/12140/ confirms that commercial API
  integration exists, but does not publish an authenticated cabinet identity,
  inventory/statistics request/response contract, permission model or
  fee/VAT basis. It is not evidence for a particular API operation.

No provider endpoint is guessed, no API requests are made for readiness and
no credential is printed or tested. MAX cabinet advertising availability
still does not establish an API placement contract.

## Required proof before connecting an actual read adapter

1. Obtain accessible primary-source documentation for the new VK Ads API,
   specifically a read-only authenticated account identity method; token
   type/scope/grant/expiry and exact account relationship; campaign identity
   and list response schema.
2. Confirm exact expected cabinet identity before inventory, on the same
   token/authorization scope. Different account, revoked authorization,
   missing, partial or ambiguous response blocks data use.
3. Confirm complete enumeration via the documented pagination, termination
   and limits. Duplicate IDs, shifting/inconsistent snapshots or malformed
   pages cannot be accepted as complete. Do not infer the empty cabinet on
   API failure.
4. Confirm statistics response schema including period boundaries, currency,
   amount scale, VAT and any fees. Do not silently substitute unknown gross
   spend with net/zero spend, and do not aggregate mismatched currencies.
5. Wire through the existing authorized provider report gateway and scope
   recheck, not a second API route. Use dedicated synthetic transport fixtures
   for account mismatch, pagination, incomplete reports, authorization errors
   and exact monetary basis. Live read proof remains separate.
6. Do not enable provider mutations or financial authorization merely because
   the read protocol can be validated. Actual spend, publication, activation
   and mutation require distinct guarded apply admission.

Until then the readiness state distinguishes disabled, not configured,
invalid local configuration and configured-but-contract-unverified.
Cabinet identity and expenses stay unknown; no actual spending assertion is
made from readiness. The public UI and existing read gateway remain fail
closed.
