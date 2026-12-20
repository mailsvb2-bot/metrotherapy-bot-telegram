"""Resolve explicit price references without storing a second catalog."""
from __future__ import annotations

import re

from services.practice_token_contract import package_by_id, telegram_stars_price

_PRICE_REF = re.compile(r"\[\[price:([a-z0-9_]{1,48}):(rub|xtr)\]\]")

def resolve_practice_price_refs(concept: str) -> tuple[str, str]:
    prices: dict[tuple[str, str], tuple[str, str]] = {}
    if "[[price:" in _PRICE_REF.sub("", concept):
        raise ValueError("invalid_practice_price_reference")
    for package_id, unit in _PRICE_REF.findall(concept):
        key = (package_id, unit)
        if key in prices:
            continue
        package = package_by_id(package_id)
        if not package.public:
            raise ValueError("practice_price_reference_requires_public_package")
        amount = package.price_rub if unit == "rub" else telegram_stars_price(package_id)
        prices[key] = (package.title, f"{amount} {'₽' if unit == 'rub' else 'XTR'}")
    body = _PRICE_REF.sub(lambda match: prices[(match[1], match[2])][1], concept)
    visual = _PRICE_REF.sub(lambda match: prices[(match[1], match[2])][0], concept)
    return body, visual
