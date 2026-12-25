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


def read_funding_view(actor_id: int, *, probe_direct: bool = False) -> dict[str, Any]:
    _actor(actor_id)
    from services.growth_yandex_balance import probe_direct_balance, read_direct_balance_snapshot

    try:
        direct_balance = (probe_direct_balance(actor_id) if probe_direct else read_direct_balance_snapshot(actor_id))
    except PermissionError:
        if probe_direct:
            raise
        direct_balance = {"state": "NOT_OBSERVED", "amount_minor": None, "currency": None, "observed_at": None}
    rows = []
    for provider, title, env_name in _PROVIDERS:
        account = os.getenv(env_name, "").strip()
        try:
            capability = read_funding_account(provider, account)
        except ValueError:
            capability = None
        rows.append({"title": title, "configured": capability is not None,
                     "verified": bool(capability and capability.verified and capability.account_identity_verified),
                     "balance": direct_balance if provider == "yandex_direct" else None, "currencies": (),
                     "official_cabinet_url": official_cabinet_url(provider)})
    history = list_funding_requests(actor_id=actor_id, limit=10)
    _actor(actor_id)
    return {"providers": rows, "history": history, "autotopup_enabled": False}


def format_funding_view(snapshot: dict[str, Any], *, include_urls: bool = True) -> str:
    lines = ["💳 Баланс и пополнение рекламы", "",
             "Деньги перечисляются непосредственно рекламной площадке. Бюджет расходов не меняется."]
    for row in snapshot["providers"]:
        observed = row["balance"]
        if observed and observed.get("state") in {"OBSERVED", "HISTORICAL_OBSERVATION"} and type(observed.get("amount_minor")) is int:
            minor = observed["amount_minor"]
            whole, fraction = divmod(abs(minor), 100)
            amount = ("-" if minor < 0 else "") + f"{whole}.{fraction:02d} {observed['currency']}"
            label = "Проверенный баланс" if observed["state"] == "OBSERVED" else "Последний подтверждённый снимок"
            lines += ["", f"{row['title']}: {label}: {amount}.", f"Получено: {observed['observed_at']}."]
        else:
            lines += ["", f"{row['title']}: баланс неизвестен; валюта и способы оплаты не подтверждены."]
            if observed and observed.get("state") == "ACCOUNT_ID_CHANGED":
                lines.append("Идентификатор кабинета изменился. Нужна проверка владельцем.")
        lines.append("Кабинет настроен." if row["configured"] else "Кабинет не настроен.")
        if include_urls and row["official_cabinet_url"]:
            lines.append("Открыть официальный кабинет: " + row["official_cabinet_url"])
    lines += ["", "MAX: отдельный рекламный баланс не создаётся.", "Автопополнение выключено.",
              "Автоматическое выставление счёта и зачисление недоступны до подтверждения финансового API.",
              "Доступно: /adfunding balance — проверка баланса Директа; /adbudget — лимиты.",
              "История запросов:"]
    if not snapshot["history"]:
        lines.append("Нет записей.")
    for row in snapshot["history"]:
        lines.append(f"{row['provider']} · {row['amount_minor']} минимальных единиц {row['currency']} · {row['status']}")
    return "\n".join(lines)
