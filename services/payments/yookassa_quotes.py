"""Immutable terms for one YooKassa practice-package invoice."""

from __future__ import annotations

from dataclasses import astuple, dataclass
from hashlib import sha256
from decimal import Decimal, InvalidOperation
from typing import Any

QUOTE_VERSION = "1"
QUOTE_PENDING = "checkout_quote_binding_pending"


def gift_token_digest(token: str) -> str:
    """Bind the gift without storing a second redeemable token."""
    return sha256(token.encode("utf-8")).hexdigest() if token else ""


@dataclass(frozen=True)
class CheckoutQuote:
    intent_id: str
    user_id: int
    package_id: str
    amount_minor: int
    currency: str
    source: str
    gift_token_digest: str

    def matches(self, metadata: dict[str, Any], amount: dict[str, Any]) -> bool:
        try:
            exact_amount = Decimal(str(amount.get("value"))) == Decimal(self.amount_minor).scaleb(-2)
        except InvalidOperation:
            return False
        return (
            exact_amount
            and amount.get("currency") == self.currency
            and metadata.get("quote_version") == QUOTE_VERSION
            and metadata.get("intent_id") == self.intent_id
            and metadata.get("kind") == "tokens"
            and metadata.get("user_id") == str(self.user_id)
            and metadata.get("external_user_id") == str(self.user_id)
            and metadata.get("package_id") == self.package_id
            and metadata.get("source") == self.source
            and gift_token_digest(str(metadata.get("gift_token") or "")) == self.gift_token_digest
        )


def reserve_checkout_quote(quote: CheckoutQuote) -> bool:
    from services.db import db, tx

    terms = astuple(quote)
    with db() as conn, tx(conn):
        conn.execute(
            """
            INSERT INTO yookassa_checkout_quotes
                (intent_id, user_id, package_id, amount_minor, currency, source, gift_token_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (intent_id) DO NOTHING
            """,
            terms,
        )
        row = conn.execute(
            """
            SELECT intent_id, user_id, package_id, amount_minor, currency, source, gift_token_digest
            FROM yookassa_checkout_quotes WHERE intent_id=?
            """,
            (quote.intent_id,),
        ).fetchone()
        return row is not None and tuple(row[index] for index in range(len(terms))) == terms


def bind_checkout_payment(quote: CheckoutQuote, provider_response: dict[str, Any]) -> bool:
    from services.db import db, tx

    payment_id = provider_response.get("id")
    metadata = provider_response.get("metadata")
    amount = provider_response.get("amount")
    if (
        not isinstance(payment_id, str)
        or not payment_id.strip()
        or not isinstance(metadata, dict)
        or not isinstance(amount, dict)
        or not quote.matches(metadata, amount)
    ):
        return False

    with db() as conn, tx(conn):
        row = conn.execute(
            """
            UPDATE yookassa_checkout_quotes SET provider_payment_id=?
            WHERE intent_id=? AND user_id=? AND package_id=? AND amount_minor=?
              AND currency=? AND source=? AND gift_token_digest=?
              AND (provider_payment_id IS NULL OR provider_payment_id=?)
            RETURNING intent_id
            """,
            (payment_id, *astuple(quote), payment_id),
        ).fetchone()
        return row is not None


def checkout_payment_problem(
    *, payment_id: str, metadata: dict[str, Any], amount: dict[str, Any]
) -> str | None:
    """Return None only for invoices issued before checkout quotes existed."""

    from services.db import db

    version = metadata.get("quote_version")
    with db() as conn:
        row = conn.execute(
            """
            SELECT intent_id, user_id, package_id, amount_minor, currency, source, gift_token_digest, provider_payment_id
            FROM yookassa_checkout_quotes WHERE provider_payment_id=?
            """,
            (payment_id,),
        ).fetchone()
        if row is None:
            if version is None:
                return None
            row = conn.execute(
                """
                SELECT intent_id, user_id, package_id, amount_minor, currency, source, gift_token_digest, provider_payment_id
                FROM yookassa_checkout_quotes WHERE intent_id=?
                """,
                (str(metadata.get("intent_id") or ""),),
            ).fetchone()
    if row is None:
        return "missing_checkout_quote"
    quote = CheckoutQuote(*(row[index] for index in range(7)))
    if not quote.matches(metadata, amount) or (row[7] is not None and row[7] != payment_id):
        return "checkout_quote_mismatch"
    return "" if row[7] == payment_id else QUOTE_PENDING
