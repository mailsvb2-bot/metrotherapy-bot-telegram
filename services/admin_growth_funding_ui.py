"""Owner-scoped shared display over the existing funding request/capability owners."""
from __future__ import annotations

import os
from typing import Any

from services.growth_funding_account import official_cabinet_url, read_funding_account
from services.growth_funding_requests import _actor, list_funding_requests

_PROVIDERS = (
    ("yandex_direct", "Яндекс Директ", "GROWTH_YANDEX_CLIENT_LOGIN"),
    ("vk_ads", "VK Реклама", "GROWTH_VK_ADS_ACCOUNT_ID"),
)


def read_funding_view(actor_id: int) -> dict[str, Any]:
    _actor(actor_id)
    rows = []
    for provider, title, env_name in _PROVIDERS:
        account = os.getenv(env_name, "").strip()
        try:
            capability = read_funding_account(provider, account)
        except ValueError:
            capability = None
        rows.append({"title": title, "configured": capability is not None,
                     "verified": bool(capability and capability.verified and capability.account_identity_verified),
                     "balance_minor": None, "currencies": (),
                     "official_cabinet_url": official_cabinet_url(provider)})
    history = list_funding_requests(actor_id=actor_id, limit=10)
    _actor(actor_id)
    return {"providers": rows, "history": history, "autotopup_enabled": False}


def format_funding_view(snapshot: dict[str, Any], *, include_urls: bool = True) -> str:
    lines = ["💳 Баланс и пополнение рекламы", "",
             "Деньги перечисляются непосредственно рекламной площадке. Бюджет расходов не меняется."]
    for row in snapshot["providers"]:
        lines += ["", f"{row['title']}: баланс неизвестен; валюта и способы оплаты не подтверждены.",
                  "Кабинет настроен." if row["configured"] else "Кабинет не настроен."]
        if include_urls and row["official_cabinet_url"]:
            lines.append("Открыть официальный кабинет: " + row["official_cabinet_url"])
    lines += ["", "MAX: отдельный рекламный баланс не создаётся.", "Автопополнение выключено.",
              "Автоматическое выставление счёта и зачисление недоступны до подтверждения финансового API.",
              "История запросов:"]
    if not snapshot["history"]:
        lines.append("Нет записей.")
    for row in snapshot["history"]:
        lines.append(f"{row['provider']} · {row['amount_minor']} минимальных единиц {row['currency']} · {row['status']}")
    return "\n".join(lines)
