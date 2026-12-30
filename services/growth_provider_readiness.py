"""Private operator diagnostics using existing provider owners; no write calls."""
from __future__ import annotations

import os
from typing import Any

from services.growth_autopilot import _require_provider_report
from services.growth_vk_campaigns import configuration_status, probe_vk_readonly
from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, YandexCampaigns
from services.growth_yandex_metrika import MetrikaBlocked, MetrikaUnavailable, YandexMetrika, metrika_configuration
from services.growth_yandex_oauth import OAuthBlocked, _refresh_client, load_yandex_oauth
from services.visual_creative_capability import visual_creative_configuration_snapshot


def connection_probe(text: str) -> str | None:
    return {"/adconnect": "", "/adconnect direct": "yandex_direct", "/adconnect metrika": "yandex_metrika",
            "/adconnect vk": "vk_ads", "/adconnect vk report": "vk_report",
            "/adconnect vk history": "vk_history"}.get(text)


def _owner(staff_id: int) -> None:
    if not _require_provider_report(staff_id):
        raise PermissionError("Только владелец.")


def _oauth_config() -> dict[str, Any]:
    try:
        cred = load_yandex_oauth(refresh_if_expiring=False)
    except OAuthBlocked:
        return {"configured": False, "state": "NOT_CONFIGURED_OR_INVALID",
                "expiry_verified": False, "refresh_verified": False,
                "direct_scope_known": False, "metrika_read_scope_known": False}
    try:
        refresh = _refresh_client(cred) is not None
    except OAuthBlocked:
        refresh = False
    return {"configured": True, "state": cred.safe_status()["state"],
            "expiry_verified": cred.expires_at is not None, "refresh_verified": refresh,
            "direct_scope_known": "direct:api" in cred.scopes,
            "metrika_read_scope_known": "metrika:read" in cred.scopes}


def build_provider_readiness_snapshot(staff_id: int, probe: str = "") -> dict[str, Any]:
    _owner(staff_id)
    if probe not in {"", "yandex_direct", "yandex_metrika", "vk_ads", "vk_report", "vk_history"}:
        raise ValueError("unknown_probe")
    oauth = _oauth_config()
    account = os.getenv("GROWTH_YANDEX_CLIENT_LOGIN", "").strip()
    metrika = metrika_configuration()
    direct: dict[str, Any] = {"account_configured": bool(account), "state": "NOT_PROBED",
                              "provider_verified": False, "campaigns_total": None, "managed_total": None}
    counter: dict[str, Any] = {"configured": bool(metrika["enabled"] and metrika["counter_id"] and
                                                  metrika["token_present"]), "state": "NOT_PROBED",
                               "owner_permission_verified": False, "goals": None}
    if probe == "yandex_direct":
        try:
            adapter = YandexCampaigns.from_env(refresh_if_expiring=False)
        except (CampaignBlocked, ValueError):
            direct["state"] = "CONFIGURATION_INVALID"
        else:
            def check_direct() -> None:
                _owner(staff_id)
                try:
                    current = YandexCampaigns.from_env(refresh_if_expiring=False)
                except (CampaignBlocked, ValueError):
                    raise PermissionError("Конфигурация изменилась.") from None
                if current != adapter:
                    raise PermissionError("Конфигурация изменилась.")

            check_direct()
            evidence = adapter.connection_readiness()
            check_direct()
            direct["state"] = "VERIFIED" if evidence["provider_verified"] else evidence["state"]
            direct["provider_verified"] = evidence["provider_verified"]
            if direct["provider_verified"]:
                try:
                    rows = adapter.list_campaign_inventory(account_scope=True)
                except (CampaignBlocked, CampaignUnconfirmed):
                    direct["state"] = "INVENTORY_UNVERIFIED"
                else:
                    direct["campaigns_total"] = len(rows)
                    direct["managed_total"] = sum(row["manageable"] is True for row in rows)
                check_direct()
    if probe == "yandex_metrika":
        try:
            adapter_m = YandexMetrika.from_env(refresh_if_expiring=False)
        except MetrikaBlocked:
            counter["state"] = "CONFIGURATION_INVALID"
        else:
            def check_metrika() -> None:
                _owner(staff_id)
                try:
                    current_m = YandexMetrika.from_env(refresh_if_expiring=False)
                except MetrikaBlocked:
                    raise PermissionError("Конфигурация изменилась.") from None
                if current_m != adapter_m or metrika_configuration() != metrika:
                    raise PermissionError("Конфигурация изменилась.")

            try:
                result = adapter_m.reconcile_goals(authorize=check_metrika)
            except (MetrikaBlocked, MetrikaUnavailable):
                counter["state"] = "PROVIDER_UNAVAILABLE"
            else:
                counter["state"] = "VERIFIED"
                counter["owner_permission_verified"] = result["owner_permission_verified"]
                counter["goals"] = {key: sum(item["status"] == key for item in result["goals"].values())
                                    for key in ("verified", "missing", "conflict")}
            check_metrika()
    _owner(staff_id)
    if account != os.getenv("GROWTH_YANDEX_CLIENT_LOGIN", "").strip() or metrika != metrika_configuration():
        raise PermissionError("Конфигурация изменилась.")
    vk_history = None
    if probe == "vk_report":
        from services.growth_vk_balance import probe_vk_report
        vk = probe_vk_report(staff_id)
    elif probe == "vk_ads":
        vk = probe_vk_readonly(lambda: _owner(staff_id))
    else:
        vk = configuration_status()
        if probe == "vk_history":
            from services.growth_vk_balance import read_vk_report_observations
            vk_history = read_vk_report_observations(staff_id)
    _owner(staff_id)
    visual = visual_creative_configuration_snapshot()
    return {"oauth": oauth, "direct": direct, "metrika": counter,
            "vk": {key: vk[key] for key in ("enabled", "state", "credentials_configured", "contract_verified",
                                                 "account_identity_verified", "inventory_verified", "campaigns", "balance", "statistics", "report_observation")},
            "vk_report_history": vk_history,
            "visual": {key: visual[key] for key in (
                "visual_creative_enabled", "visual_creative_studio_enabled", "visual_creative_gateway_configured",
                "visual_creative_gateway_secure_transport", "visual_creative_gateway_token_configured",
                "visual_creative_country_configured", "visual_creative_budget_blocked")},
            "writes_authorized": False}


def format_passive_conversion_configuration(snapshot: dict[str, Any]) -> str:
    """Present local settings separately from externally verified readiness."""
    direct, oauth, metrika, vk = (snapshot[key] for key in ("direct", "oauth", "metrika", "vk"))
    ready = bool(direct["account_configured"] and oauth["configured"])
    return "\n".join([
        "Подключения для конверсий · только локальная конфигурация",
        f"— Директ: {'кабинет и OAuth настроены' if ready else 'кабинет или OAuth не настроены'}; OAuth: {oauth['state']}.",
        f"— Метрика: {'счётчик и OAuth настроены' if metrika['configured'] else 'чтение не настроено'}.",
        f"— VK Реклама: {vk['state']}.",
        "Кабинеты, права и цели внешней отправки здесь не проверялись. Отправка запрещена даже при наличии реквизитов.",
        "Для отдельной проверки чтения: /adconnect direct · /adconnect metrika · /adconnect vk.",
    ])


def format_provider_readiness(snapshot: dict[str, Any]) -> str:
    def yes(v: object) -> str:
        return "да" if v else "нет"
    d, m, o, v, visual = (snapshot[key] for key in ("direct", "metrika", "oauth", "vk", "visual"))
    direct_counts = ("не подтверждены" if d["campaigns_total"] is None else
                     f"{d['campaigns_total']}, под управлением: {d['managed_total']}")
    goals = ("не подтверждены" if m["goals"] is None else
             f"{m['goals']['verified']} подтверждены, {m['goals']['missing']} отсутствуют, {m['goals']['conflict']} конфликтов")
    balance = v.get("balance")
    balance_text = "Баланс VK: не подтверждён."
    if balance is not None and type(balance.get("amount_minor")) is int and type(balance.get("held_minor")) is int:
        from services.growth_autopilot_core import money_rub_from_minor
        balance_text = (f"Номинальный баланс VK: {money_rub_from_minor(balance['amount_minor'])}; "
                        f"удержано: {money_rub_from_minor(balance['held_minor'])}. Не разрешение на расходы.")
    stats = v.get("statistics")
    stats_text = ""
    if stats is not None:
        if stats["state"] == "PROVIDER_REPORTED_TOTALS":
            from services.growth_autopilot_core import money_rub_from_minor
            stats_text = (f"VK за {stats['since']} — {stats['until']}: показы {stats['impressions']}, клики {stats['clicks']}, "
                          f"списания по базовому отчёту {money_rub_from_minor(stats['reported_spend_minor'])}. НДС, комиссии и полный расход не подтверждены.\n"
                          f"Расчётное среднее по 7 завершённым дням базового отчёта (до копейки вниз): {money_rub_from_minor(stats['reported_spend_minor'] // 7)}/день. "
                          "Расход за 24 часа, 30 дней и прогноз исчерпания средств не подтверждены.\n")
        else:
            stats_text = f"VK за {stats['since']} — {stats['until']}: нет полного подтверждённого отчёта, расход не принят за ноль.\n"
    if stats is not None:
        observation = v.get("report_observation")
        if observation == "OBSERVATION_SAVED":
            stats_text += "Снимок сохранён локально: /adconnect vk history.\n"
        elif observation == "ACCOUNT_ID_CHANGED":
            stats_text += "История недоступна: обнаружено расхождение идентичности кабинета или снимка.\n"
        else:
            stats_text += "Новый исторический снимок не сохранён.\n"
    history_text = _format_vk_history(snapshot.get("vk_report_history"))
    return (
        "🔌 Подключения рекламного контура\n\n"
        f"OAuth Яндекс: {o['state']}; срок известен: {yes(o['expiry_verified'])}; "
        f"обновление настроено: {yes(o['refresh_verified'])}; право Direct API: {yes(o['direct_scope_known'])}.\n"
        f"Директ: {d['state']}; кабинет настроен: {yes(d['account_configured'])}; кампании: {direct_counts}.\n"
        f"Метрика: {m['state']}; владелец подтверждён: {yes(m['owner_permission_verified'])}; цели: {goals}.\n"
        f"VK Реклама: {v['state']}; кабинет подтверждён: {yes(v['account_identity_verified'])}; "
        f"кампаний: {v['campaigns'] if v['inventory_verified'] else 'не подтверждены'}; "
        f"полный контракт управления: {yes(v['contract_verified'])}.\n"
        f"{balance_text}\n{stats_text}{history_text}"
        f"Creative Studio: {yes(visual['visual_creative_studio_enabled'])}; шлюз настроен: "
        f"{yes(visual['visual_creative_gateway_configured'])}; HTTPS: "
        f"{yes(visual['visual_creative_gateway_secure_transport'])}; бюджетная блокировка: "
        f"{yes(visual['visual_creative_budget_blocked'])}.\n\n"
        "Проверка только чтения. Балансы и право на пополнение не подтверждены. "
        "Платежи, генерация и изменение кампаний не выполняются."
    )


def _format_vk_history(history: dict[str, Any] | None) -> str:
    if history is None:
        return ""
    from services.growth_autopilot_core import money_rub_from_minor
    lines = ["История локальных снимков VK (без обращения к площадке)."]
    state = history["state"]
    if state == "HISTORICAL_OBSERVATIONS":
        for row in history["rows"]:
            lines.append(f"{row['observed_at'][:16]} UTC · {row['since']} — {row['until']} · "
                         f"кампаний в снимке {row['campaign_count']}, показы {row['impressions']}, клики {row['clicks']} · "
                         f"базовый отчёт {money_rub_from_minor(row['reported_spend_minor'])}, "
                         f"расчётное среднее {money_rub_from_minor(row['reported_average_daily_minor'])}/день.")
            if row["same_scope_revision"]:
                lines.append("Площадка изменила базовый отчёт за тот же период и набор кампаний; нужна сверка.")
    elif state == "NO_OBSERVATIONS":
        lines.append("Сохранённых полных подтверждённых снимков нет.")
    elif state == "ACCOUNT_ID_CHANGED":
        lines.append("История недоступна: расхождение кабинета или повреждение снимка.")
    else:
        lines.append("История недоступна: нет актуального подтверждения конфигурации или хранилища.")
    lines.append("Это история агрегированных наблюдений, не история платежей. НДС, комиссии и полный расход неизвестны. "
                 "24 часа, 30 дней и прогноз остатка не подтверждены. Разные периоды или наборы кампаний не сравниваются.")
    return "\n".join(lines)+"\n"
