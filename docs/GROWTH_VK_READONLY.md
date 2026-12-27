# VK Ads account and campaign inventory (read-only)

Configure `GROWTH_VK_ADS_ENABLED=1`, the exact numeric `GROWTH_VK_ADS_ACCOUNT_ID`,
`GROWTH_VK_ADS_OAUTH_TOKEN_FILE` pointing to an owner-only 0600 regular file in
a private owner-controlled directory. The credential file uses the original
OAuth acquisition shape: `client_id`, `client_secret`, `obtained_at` (unix
seconds), `tokens` with `access_token`, `refresh_token`, `expires_in`, `token_type`.
Never paste credentials into logs, chat, source or environment variables.

The explicit private owner `/adconnect vk` command (Telegram, VK, MAX) or
Telegram admin connection button verifies the exact account via GET
`/api/v3/user.json`, then reads the complete bounded campaign inventory via GET
`/api/v2/ad_plans.json`. No implicit network operations on the menu/readiness
snapshot. The result only exposes status and count, never account PII or secrets.
An incomplete, mismatched or unverified inventory cannot become zero campaigns.
The owner may explicitly request `/adfunding vk` for the provider-reported
nominal account balance and held amount. Its normalized credential-bound
observation is retained in existing engine state; an old observation is
historical, and an ambiguous identity or rotated credential cannot authorize
a planning handoff. The fresh verified RUB identity enables only
`/adfunding plan vk 500 RUB`, followed by one explicit confirmation to the
official generic VK cabinet (not an invoice, transaction or payment link).
`/adconnect vk report` requests the
previous seven complete provider reporting dates. An empty or incomplete
statistics response is unknown, not zero spend. The reported base cost is not
verified gross cost (VAT, fees and reconciliation are not established); it
must not feed campaign profitability or automatic budget decisions. The
existing exact report response also records a local bounded snapshot (at most
four observations), with the account, financial account, credential and exact
campaign-set bindings kept as digests, provider source, period and observed time.
The owner can reopen it from Telegram, VK or MAX with `/adconnect vk history`
or the Telegram history button without another provider call. Repeated
identical reports update observation time without duplicating history;
revisions are called out only for the same dates and identical campaign set.
Credential rotation requires another explicit successful read; financial
account conflicts or corrupt observations hide history. No unsupported or
missing report is interpreted as zero. The simple seven-day base-report
average is rounded down to the kopeck; it is not gross cost or a depletion
forecast. 24-hour/30-day gross costs, account-wide costs outside the returned
campaign inventory, transaction history, provider credits, fees, VAT and
provider payment links remain unverified. No new transport endpoints or
report periods are enabled; primary official User/AdPlans/Statistics docs
were not independently accessible on 27 December. The observation cache is
not a ledger, funding source or authorization to change advertising budgets.
`require_verified_contract` remains blocked for campaign and financial
operations. The global budget guard treats the credential file as an
unverified external obligation.

The protected credential owner refreshes near expiry only during an explicit
owner probe using the documented refresh grant. Single flight is enforced by
an exclusive file lock; uncertain responses leave a durable marker and cannot
be blindly retried. A confirmed rotation atomically replaces the private token
file; concurrent readers recheck identity. No token refresh implies spending.

Official contract: [Authorization](https://ads.vk.ru/en/doc/api/info/Authorization),
[User](https://ads.vk.ru/en/doc/api/resource/User),
[AdPlans](https://ads.vk.ru/en/doc/api/resource/AdPlans).
Actual production credential setup and external read verification are separate
from local tests. No write permission, advertising publication, conversion upload,
budget change, top-up or payment is granted by this integration.
