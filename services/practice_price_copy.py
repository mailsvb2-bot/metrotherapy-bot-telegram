"""Resolve explicit price references without storing a second catalog."""
from __future__ import annotations

import re

from services.practice_package_prices import current_price, price_snapshot
from services.practice_token_contract import package_by_id

_PRICE_REF = re.compile(r"\[\[price:([a-z0-9_]{1,48}):(rub|xtr)\]\]")

def resolve_practice_price_refs(concept: str) -> tuple[str, str]:
    prices: dict[tuple[str, str], tuple[str, str]] = {}
    if "[[price:" in _PRICE_REF.sub("", concept):
        raise ValueError("invalid_practice_price_reference")
    references = _PRICE_REF.findall(concept)
    snapshot = price_snapshot() if references else {}
    for package_id, unit in references:
        key = (package_id, unit)
        if key in prices:
            continue
        package = package_by_id(package_id)
        if not package.public:
            raise ValueError("practice_price_reference_requires_public_package")
        current = current_price(package_id, prices=snapshot)
        amount = current.rub if unit == "rub" else current.xtr
        prices[key] = (package.title, f"{amount} {'₽' if unit == 'rub' else 'XTR'}")
    body = _PRICE_REF.sub(lambda match: prices[(match[1], match[2])][1], concept)
    visual = _PRICE_REF.sub(lambda match: prices[(match[1], match[2])][0], concept)
    return body, visual
