from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from services.messenger.provider_receipt import receipt_digest
from services.messenger.provider_transport import single_attempt_scope
from services.premium_entitlements import (
    claim_premium_delivery, mark_delivery_failed, mark_delivery_sent, pending_delivery, premium_delivery_claim_current,
)


@dataclass(frozen=True)
class PremiumDeliveryRunResult:
    sent: int = 0
    failed: int = 0
    skipped: int = 0


class MemorySender:
    def __init__(self, platform: str = "max") -> None:
        self.platform = platform
        self.messages: list[tuple[str, str, dict[str, Any]]] = []

    async def send_text(self, external_user_id: str, text: str, **kwargs: Any) -> Any:
        self.messages.append((str(external_user_id), text, dict(kwargs)))
        if self.platform == "telegram":
            return SimpleNamespace(chat=SimpleNamespace(type="private", id=int(external_user_id)), message_id=len(self.messages))
        if self.platform == "vk":
            return len(self.messages)
        return {"recipient":{"chat_type":"dialog","user_id":external_user_id},"body":{"mid":f"synthetic-{len(self.messages)}"}}


class PremiumDeliveryEgressBlocked(RuntimeError):
    """Ownership was revoked before the provider call."""


async def flush_premium_delivery_outbox(*, senders: Any, limit: int = 20) -> PremiumDeliveryRunResult:
    sent = 0
    failed = 0
    skipped = 0
    for snapshot in pending_delivery(limit=limit):
        delivery_id = int(snapshot["id"])
        item = claim_premium_delivery(delivery_id)
        if item is None:
            skipped += 1
            continue
        token = str(item["claim_token"])
        platform = str(item["platform"])
        external_user_id = (item.get("external_user_id") or "").strip()
        sender = senders.get(platform) if hasattr(senders, "get") else None
        if sender is None or not external_user_id:
            skipped += 1
            mark_delivery_failed(delivery_id, "missing_sender_or_external_user_id",
                                 claim_token=token, external_attempted=False)
            continue
        def preflight():
            if not premium_delivery_claim_current(delivery_id, token):
                raise PremiumDeliveryEgressBlocked("premium_delivery_claim_not_current")

        try:
            preflight()
            from runtime.messenger_senders import provider_delivery_scope

            with provider_delivery_scope(f"premium:{delivery_id}:{token}"), single_attempt_scope(before_egress=preflight):
                ack = await sender.send_text(external_user_id, str(item["body"]), disable_link_preview=True)
        except PremiumDeliveryEgressBlocked:
            skipped += 1
            mark_delivery_failed(delivery_id, "premium_delivery_claim_not_current", claim_token=token, external_attempted=False)
            continue
        except Exception as exc:  # validator: allow-wide-except
            failed += 1
            mark_delivery_failed(delivery_id, type(exc).__name__, claim_token=token, external_attempted=True)
            continue
        digest = receipt_digest(platform, external_user_id, ack)
        if digest is None:
            failed += 1
            mark_delivery_failed(delivery_id, "provider_ack_unconfirmed", claim_token=token, external_attempted=True)
            continue
        if mark_delivery_sent(delivery_id, claim_token=token, receipt_digest=digest):
            sent += 1
        else:
            failed += 1
    return PremiumDeliveryRunResult(sent=sent, failed=failed, skipped=skipped)
