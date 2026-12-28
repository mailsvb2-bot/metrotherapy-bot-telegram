"""Strict linked Stars payload contract; no invoice emission or settlement routing.

The existing payment owner may adopt this reader only together with durable
payer/canonical receipt, grant admission and refund handling. Do not route a
v3 provider receipt into the single-id legacy order by parsing alone.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from services.gift_claims import is_gift_token, normalize_gift_token
from services.practice_token_contract import package_by_id

MAX_TELEGRAM_PAYER = (1 << 52) - 1
MAX_CANONICAL_ACCOUNT = (1 << 63) - 1


@dataclass(frozen=True)
class LinkedStarsPayload:
    telegram_payer_external_id: int
    canonical_account_id: int
    package_id: str
    amount_xtr: int
    gift_token: str
    invoice_reference: str


def _positive_base36(value: str, *, limit: int) -> int:
    if not re.fullmatch(r"[1-9a-z][0-9a-z]{0,12}", value):
        raise ValueError("stars_linked_payload_invalid")
    decoded = int(value, 36)
    if not 0 < decoded <= limit:
        raise ValueError("stars_linked_payload_invalid")
    return decoded


def parse_linked_stars_payload(payload: str) -> LinkedStarsPayload:
    """Parse only the canonical bounded v3 wire form, never guess an alias."""
    if not isinstance(payload, str) or not payload.isascii() or not 1 <= len(payload) <= 128:
        raise ValueError("stars_linked_payload_invalid")
    parts = payload.split(":")
    if len(parts) not in {8, 9} or parts[:2] != ["xtr", "v3"]:
        raise ValueError("stars_linked_payload_invalid")
    kind = parts[2]
    if (kind == "p" and len(parts) != 8) or (kind == "g" and len(parts) != 9) or kind not in {"p", "g"}:
        raise ValueError("stars_linked_payload_invalid")
    payer = _positive_base36(parts[3], limit=MAX_TELEGRAM_PAYER)
    canonical = _positive_base36(parts[4], limit=MAX_CANONICAL_ACCOUNT)
    if payer == canonical:
        raise ValueError("stars_linked_payload_invalid")
    package = package_by_id(parts[5])
    if not package.public or package.package_id != parts[5]:
        raise ValueError("stars_linked_payload_invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,5}", parts[6]):
        raise ValueError("stars_linked_payload_invalid")
    amount = int(parts[6])
    if amount > 100_000:
        raise ValueError("stars_linked_payload_invalid")
    gift = parts[7] if kind == "g" else ""
    if kind == "g" and (normalize_gift_token(gift) != gift or not is_gift_token(gift)):
        raise ValueError("stars_linked_payload_invalid")
    if not re.fullmatch(r"[a-f0-9]{24}", parts[-1]):
        raise ValueError("stars_linked_payload_invalid")
    return LinkedStarsPayload(
        telegram_payer_external_id=payer,
        canonical_account_id=canonical,
        package_id=package.package_id,
        amount_xtr=amount,
        gift_token=gift,
        invoice_reference=hashlib.sha256(payload.encode("ascii")).hexdigest(),
    )
