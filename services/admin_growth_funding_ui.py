"""Owner-scoped shared display over the existing funding request/capability owners."""
from __future__ import annotations

import os
import re
from datetime import timedelta
from typing import Any

from services.growth_funding_account import official_cabinet_url, read_funding_account
from services.growth_funding_requests import _actor, _now, _utc, list_funding_requests

_PROVIDERS = (
    ("yandex_direct", "Яндекс Директ", "GROWTH_YANDEX_CLIENT_LOGIN"),
    ("vk_ads", "VK Реклама", "GROWTH_VK_ADS_ACCOUNT_ID"),
)


def read_funding_view(actor_id: int, *, probe_direct: bool = False, probe_forecast: bool = False) -> dict[str, Any]:
    _actor(actor_id)
    from services.growth_yandex_balance import probe_direct_balance, read_direct_balance_snapshot

    forecast = None
    if probe_direct and probe_forecast:
        raise ValueError("ambiguous_funding_probe")
    try:
        if probe_forecast:
            from services.growth_autopilot import build_provider_depletion_forecast
            forecast = build_provider_depletion_forecast(staff_id=actor_id)
            direct_balance = forecast["balance"]
        else:
            direct_balance = (probe_direct_balance(actor_id) if probe_direct else read_direct_balance_snapshot(actor_id))
    except PermissionError:
        if probe_direct or probe_forecast:
            raise
        direct_balance = {"state": "NOT_OBSERVED", "amount_minor": None, "currency": None, "observed_at": None}
    rows = []
    for provider, title, env_name in _PROVIDERS:
        account = os.getenv(env_name, "").strip()
        try:
            capability = read_funding_account(provider, account)
        except ValueError:
            capability = None
        now = _now()
        verified = bool(capability and capability.provider == provider and capability.account_id == account
                        and capability.verified is True and capability.account_identity_verified is True
                        and _utc(capability.verified_at) and now-timedelta(minutes=15) <= capability.verified_at <= now
                        and capability.manual_provider_url == official_cabinet_url(provider)
                        and type(capability.minimum_amount_minor) is int and type(capability.maximum_amount_minor) is int
                        and 0 < capability.minimum_amount_minor <= capability.maximum_amount_minor
                        and isinstance(capability.supported_currencies, tuple) and capability.supported_currencies
                        and all(isinstance(c, str) and re.fullmatch(r"[A-Z]{3}", c) for c in capability.supported_currencies))
        rows.append({"title": title, "configured": capability is not None, "provider": provider,
                     "verified": verified,
                     "balance": direct_balance if provider == "yandex_direct" else None,
                     "currencies": capability.supported_currencies if verified else (),
                     "official_cabinet_url": official_cabinet_url(provider)})
    history = list_funding_requests(actor_id=actor_id, limit=10)
    _actor(actor_id)
    return {"providers": rows, "history": history, "autotopup_enabled": False, "depletion": forecast}


def _forecast_lines(depletion: dict[str, Any]) -> list[str]:
    from services.growth_autopilot_core import money_rub_from_minor

    forecast = depletion["forecast"]
    lines = ["", "Прогноз исчерпания средств · весь кабинет Директа, не только Метротерапия.",
             "Расход по отчёту с НДС; завершённые календарные дни по МСК, не скользящие 24 часа."]
    if depletion.get("as_of"):
        lines.append(f"Сверка: {depletion['as_of']}; кампаний: {depletion['campaigns_total']}.")
    for row in forecast["periods"]:
        value = row["spend_minor"]
        amount = ("не подтверждён: нет полной разбивки кабинет × день" if value is None else
                  money_rub_from_minor(value) + f"; среднее в день {money_rub_from_minor(row['average_daily_minor'])}")
        lines.append(f"• {row['days']} дн. ({row['since']} — {row['until']}): {amount}.")
    weekly = forecast["weekly_commitments_minor"]
    if type(weekly) is int:
        lines.append("Плановый недельный резерв активных кампаний с НДС: " + money_rub_from_minor(weekly) + ". Не фактический расход.")
    if forecast["state"] == "SCENARIO":
        hours = forecast["depletion_hours"]
        interval = ("более 30 дней" if hours > 30*24 else
                    f"{hours//24} дн. {hours%24} ч." if hours >= 24 else f"{hours} ч." if hours else "менее часа")
        lines.extend(["Консервативный расчётный темп: " + money_rub_from_minor(forecast["daily_rate_minor"]) + "/день.",
                      "При сохранении этого темпа номинального остатка хватит примерно на " + interval,
                      "Расчётная нехватка на 7 дней: " + money_rub_from_minor(forecast["recommended_topup_minor"]) + ".",
                      "Это сценарная рекомендация, не счёт к оплате, не подтверждённая сумма пополнения и не разрешение на расходы."])
    else:
        reasons = {"BALANCE_UNAVAILABLE": "нет свежего рублёвого баланса",
                   "BALANCE_CHANGED": "баланс или идентификатор кабинета изменился",
                   "SPEND_UNAVAILABLE": "отчёт расходов или полный инвентарь не подтверждён",
                   "STALE_EVIDENCE": "наблюдения устарели, нужна новая сверка",
                   "CURRENT_COMMITMENTS_UNKNOWN": "не подтверждены текущие лимиты кампаний",
                   "NO_ACTIVE_COMMITMENTS": "нет подтверждённых активных обязательств",
                   "NO_OBSERVED_SPEND": "нет положительного наблюдаемого расхода",
                   "ESTIMATE_OUT_OF_RANGE": "расчётная сумма вне допустимого диапазона"}
        lines.append("Прогноз и рекомендуемое пополнение недоступны: "
                     + reasons.get(forecast["state"], "недостаточно полных данных по всем дням") + ".")
    lines.append("Статистика площадки может уточняться. Локальный бюджет и баланс не изменены.")
    return lines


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
        if row.get("verified") and row.get("currencies"):
            alias = "direct" if row["provider"] == "yandex_direct" else "vk"
            lines.append("Подтверждённые валюты запроса: " + ", ".join(row["currencies"]) + ".")
            lines.append(f"Подготовить локальный запрос: /adfunding request {alias} СУММА ВАЛЮТА minor.")
            lines.append("Сумма в минимальных единицах; для RUB также можно в рублях без minor.")
        if include_urls and row["official_cabinet_url"]:
            lines.append("Открыть официальный кабинет: " + row["official_cabinet_url"])
    if snapshot.get("depletion") is not None:
        lines.extend(_forecast_lines(snapshot["depletion"]))
    lines += ["", "MAX: отдельный рекламный баланс не создаётся.", "Автопополнение выключено.",
              "Автоматическое выставление счёта и зачисление недоступны до подтверждения финансового API.",
              "Доступно: /adfunding balance — проверка баланса Директа; /adfunding forecast — прогноз; /adbudget — лимиты.",
              "История запросов:"]
    if not snapshot["history"]:
        lines.append("Нет записей.")
    for row in snapshot["history"]:
        lines.append(f"{row['provider']} · {row['amount_minor']} минимальных единиц {row['currency']} · {row['status']}")
        lines.append(f"/adfunding status {row['request_id']}")
    return "\n".join(lines)
