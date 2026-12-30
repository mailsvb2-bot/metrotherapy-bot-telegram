# Canonical invitation ownership and rollout

Friend recommendations are functional referral links, not advertising consent or a paid acquisition event. An accepted referral is stored once by the existing referrals owner, with the exact current active recipient account and an existing active referrer account. Existing referral and reward records are not rewritten. A functional invitation closes the previous measured entry on that channel, without recording the invitation payload in acquisition evidence. Native VK referral metadata is processed before the actual command (which can already open tariffs); Telegram and MAX use their private entry paths. Historical Telegram start markers written with no event source remain veto-only evidence when their recorded platform matches: they cannot authorize measurement or attribute a new conversion. The invitation does not withdraw measurement consent on another channel.

Telegram share buttons and contact-picker use the human sender in their own private chat and the current canonical identity; VK and MAX copied text uses the same canonical invitation purpose. The private picker is scoped both to the current account incarnation and unique Telegram request identifier. A relink, detached identity, changed configured endpoint, or stale selection cannot dispatch the old invitation.

Payload compatibility:
- The reader always accepts `ref_v2_<canonical account id>` subject to current identity and existing referrer evidence.
- Existing `ref_<numeric>` is accepted only when the number names an active account with an identity and is not also a Telegram external ID bound to another account. No guessed remapping is performed.
- `REFERRAL_CANONICAL_LINKS_ENABLED` defaults off. While off the issuer emits only safe legacy links; if the canonical number has ambiguous historical meaning, the user is offered ordinary entry without referral credit. The flag is not an advertising or payment authorization.
- Enable the flag only after the reader-compatible release is deployed and verified and the rollback target also supports the V2 reader. The previous binary can still open the bot for a V2 link but does not recognize referral credit. Do not start issuing V2 while that binary remains the required rollback target.

Test-only traffic must use isolated user identities and no real provider calls, payments, referral payouts, external conversions or advertising spend. A native provider message envelope is not a physical-device acceptance claim.
