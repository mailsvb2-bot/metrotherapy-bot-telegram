"""Owner-scoped shared display over the existing funding request/capability owners."""
from __future__ import annotations

import os
import re
from datetime import timedelta
from typing import Any

from services.growth_funding_account import official_cabinet_url, read_funding_account
from services.growth_funding_requests import _actor, _now, _utc, list_funding_requests, read_funding_attention

_PROVIDERS = (
    ("yandex_direct", "Яндекс Директ", "GROWTH_YANDEX_CLIENT_LOGIN"),
    ("vk_ads", "VK Реклама", "GROWTH_VK_ADS_ACCOUNT_ID"),
)


def read_funding_view(actor_id: int, *, probe_direct: bool = False, probe_forecast: bool = False, probe_vk: bool = False) -> dict[str, Any]:
    _actor(actor_id)
    from services.growth_yandex_balance import probe_direct_balance, read_direct_balance_snapshot
    from services.growth_funding_account import read_funding_account_identity

    forecast = None
    if sum((probe_direct, probe_forecast, probe_vk)) > 1:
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
    from services.growth_vk_balance import probe_vk_funding_balance, read_vk_balance_snapshot
    try:
        vk_balance = probe_vk_funding_balance(actor_id) if probe_vk else read_vk_balance_snapshot(actor_id)
    except PermissionError:
        if probe_vk:
            raise
        vk_balance = None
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
        try:
            identity = read_funding_account_identity(actor_id, provider, account, now=now)
        except (PermissionError, ValueError, OSError):
            identity = {"state": "ACCOUNT_UNVERIFIED", "account_currency": None, "observed_at": None}
        rows.append({"title": title, "configured": capability is not None, "provider": provider,
                     "identity": {key: identity.get(key) for key in ("state", "account_currency", "observed_at")},
                     "verified": verified,
                     "balance": direct_balance if provider == "yandex_direct" else vk_balance,
                     "currencies": capability.supported_currencies if verified else (),
                     "official_cabinet_url": official_cabinet_url(provider)})
    history = list_funding_requests(actor_id=actor_id, limit=10)
    attention = read_funding_attention(actor_id=actor_id, limit=1)
    from services.growth_funding_warnings import read_warning_policy, funding_monitor_snapshot
    policy = read_warning_policy(actor_id)
    monitor = funding_monitor_snapshot(actor_id)
    from services.growth_funding_notification_preference import read_notification_preference
    notification = read_notification_preference(actor_id)
    _actor(actor_id)
    return {"providers": rows, "history": history, "attention": attention, "autotopup_enabled": False, "depletion": forecast,
            "warning_policy": policy, "notification_preference": notification, "monitor": monitor}


def _forecast_lines(depletion: dict[str, Any], *, dispatch_state: str | None = None) -> list[str]:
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
    status = depletion.get("warning")
    if status == "RECORDED":
        lines.append("Зафиксировано новое локальное предупреждение. Уведомление не отправлено." if dispatch_state in (None, "NOT_ENQUEUED") else
                     "Зафиксировано новое предупреждение; статус отдельной доставки указан ниже.")
    elif status == "ALREADY_RECORDED":
        lines.append("Предупреждение этого периода уже зарегистрировано; повторная запись не создана.")
    elif status in {"UNVERIFIED", "UNAVAILABLE"}:
        lines.append("Новое предупреждение не подтверждено; прежний эпизод не закрыт.")
    lines.append("Статистика площадки может уточняться. Локальный бюджет и баланс не изменены.")
    return lines


def format_warning_policy(policy: dict[str, Any]) -> str:
    from services.growth_autopilot_core import money_rub_from_minor

    mode = "ручной" if policy["mode"] == "manual" else "рекомендательный"
    threshold = policy["threshold_minor"]
    text = ["Режим пополнения: "+mode+". Автопополнение выключено.",
            "Минимум баланса: "+(money_rub_from_minor(threshold) if threshold is not None else "не установлен")+".",
            "Предупреждения начинаются с локальной подтверждённой сверки; автопополнение не связано с доставкой."]
    if policy["available"]:
        text.append(f"Изменить: /adfunding policy manual|recommend СУММА_РУБ|off {policy['version']} {policy['account_tag']}")
        text.append("Рекомендательный режим: ниже/равно минимуму или прогноз исчерпания ≤24 ч. Только после свежей полной сверки.")
    else:
        text.append("Сначала подтвердите рублёвый баланс кабинета командой /adfunding balance.")
    warning = policy["warning"]
    if warning is not None:
        text.append("Открытый эпизод по последней подтверждённой сверке: "
                    + warning["as_of"] + "; рекомендация " + money_rub_from_minor(warning["recommended_minor"])
                    + ". Это не текущий баланс и не счёт; запись сама по себе не подтверждает доставку.")
        if warning.get("notification_state") == "TRANSPORT_UNPROVEN" and warning.get("dispatch_state", "NOT_ENQUEUED") == "NOT_ENQUEUED":
            text.append("Для эпизода сохранено намерение уведомить; транспорт не подтверждён, в очередь доставки не добавлено.")
    return "\n".join(text)


def format_notification_preference(preference: dict[str, Any]) -> str:
    enabled = preference.get("delivery_feature_enabled") is True
    lines = ["Уведомления о рекламном балансе: " +
             ("режим единственной попытки включён; доступность площадок не подтверждена." if enabled else "доставка не настроена.")]
    if preference["recipient_verified"]:
        lines.append("Согласие сохранено для личного чата " + preference["platform"] + (". Только свежий эпизод и единственная попытка." if enabled else ". Отправка не включена."))
    elif preference.get("consent_saved"):
        lines.append("Ранее выбранный получатель больше не подтверждён; отправка блокируется.")
    elif preference["state"] == "OTHER_OWNER":
        lines.append("Получатель настроен другим владельцем; реквизиты скрыты.")
    else:
        lines.append("Согласие на будущую доставку не активно.")
    states = {
        "CABINET_UNVERIFIED": "Нет свежего подтверждения текущего кабинета и валюты.",
        "NO_RECOMMENDATION_POLICY": "Рекомендательный режим не включён.",
        "NO_OPEN_WARNING": "Нет открытого предупреждения.",
        "OTHER_OWNER": "Предупреждение или согласие принадлежит другому владельцу.",
        "CONSENT_VERSION_CHANGED": "Согласие изменилось после создания предупреждения; старый эпизод не переадресуется.",
        "WARNING_EVIDENCE_CHANGED": "После предупреждения получен другой снимок; старые факты не подтверждают отправку.",
        "WARNING_EVIDENCE_UNVERIFIED": "Доказательство предупреждения не подтверждено.",
        "WARNING_EVIDENCE_STALE": "Снимок предупреждения устарел.",
        "LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED": "Локальные факты и получатель подтверждены; безопасный транспорт не готов.",
        "UNAVAILABLE": "Проверка готовности недоступна.",
    }
    episode_state = preference.get("episode_state")
    state = states.get(episode_state) if isinstance(episode_state, str) else None
    if state and not (enabled and preference.get("episode_state") == "LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED"
                      and preference.get("dispatch_state") not in (None, "NOT_ENQUEUED")):
        lines.append(state)
    blockers = {
        "NO_UNSOLICITED_OUTBOX": "Нет подтверждённой очереди независимых уведомлений Telegram.",
        "INBOUND_REPLY_ONLY": "Очередь поддерживает только ответы на входящие события.",
        "AMBIGUOUS_RETRY_UNSAFE": "Нет безопасной сверки неоднозначного ответа или сбоя отправки.",
        "ACCEPTANCE_RECONCILIATION_UNPROVEN": "Подтверждение принятия сообщения площадкой не проверено.",
    }
    lines.extend(blockers[key] for key in preference.get("transport_blockers", []) if key in blockers)
    dispatch_state = preference.get("dispatch_state")
    outcomes = {
        "QUEUED": ("Предупреждение ожидает единственной попытки отправки." if enabled else
                   "Предупреждение было поставлено в очередь; режим выключен, отправка не разрешена."),
        "ATTEMPTING": "Единственная попытка начата; приём площадкой ещё не подтверждён.",
        "ACCEPTED": "Площадка приняла сообщение; прочтение не подтверждено.",
        "UNKNOWN": "Результат отправки неизвестен; автоматический повтор запрещён.",
        "BLOCKED": "Отправка остановлена до обращения к площадке.",
    }
    outcome = outcomes.get(dispatch_state) if isinstance(dispatch_state, str) else None
    if outcome:
        lines.append(outcome)
    if preference["available"]:
        lines.append(f"В личном чате: /adfunding notify on|off {preference['version']} {preference['account_tag']}")
        lines.append("Это выбор получателя будущих предупреждений. Повтор после неоднозначного ответа запрещён." if enabled else
                     "Это только выбор получателя будущих предупреждений, не запуск автоматической рассылки.")
    else:
        lines.append("Нужен подтверждённый кабинет и личный аккаунт владельца.")
    return "\n".join(lines)


_HISTORY_REASON_LABELS = {
    "validated_local_only": "Создан локальный запрос по подтверждённым возможностям; не выставлен счёт.",
    "confirmation_rotated": "Обновлено одноразовое подтверждение запроса.",
    "official_cabinet_handoff_confirmed": "Подтверждён только переход в официальный кабинет.",
    "verification_requested_not_payment_proof": "Запрошена сверка; это не подтверждение платежа.",
    "handoff_expired_payment_unknown": "Срок перехода истёк; зачисление неизвестно, нужна сверка.",
    "exact_provider_proof_unavailable": "Точного доказательства зачисления нет; нужна сверка.",
    "exact_provider_transaction_verified": "Ранее зафиксировано точное доказательство зачисления от провайдера.",
    "local_request_cancelled": "Отменён локальный запрос, не внешний платёж.",
    "planning_preview_local_only": "Записана локальная планируемая сумма, не запрос провайдера.",
    "planning_preview_rotated": "Обновлено подтверждение локального плана.",
    "planning_generic_cabinet_handoff": "Подтверждён только переход в общий кабинет, не платёжная ссылка.",
    "local_plan_cancelled_not_payment": "Отменена запись плана, не внешний платёж.",
    "local_plan_expired": "Истёк срок локального плана, зачисление не проверялось.",
    "confirmation_expired": "Истёк срок локального подтверждения.",
}


def format_funding_history_page(snapshot: dict[str, Any]) -> str:
    lines = ["История запросов пополнения", "Все Ваши локальные записи, включая завершённые и истёкшие.",
             "Это история конкретных кабинетов, не текущие балансы и не подтверждение новых платежей."]
    if not snapshot["items"]:
        lines.append("На этой странице записей нет.")
    for row in snapshot["items"]:
        if row.get("complete") is not True:
            lines.append("История не подтверждена.")
        else:
            kind = "локальный план" if row["request_kind"] == "planning_only" else "локальный запрос"
            lines.append(f"{row['created_at']} · {row['provider']} · {kind} · {row['amount_minor']} минимальных единиц {row['currency']} · {row['status']}")
        lines.append(f"/adfunding timeline {row['request_id']}")
    if snapshot["next_cursor"] is not None:
        lines.append(f"Следующая страница: /adfunding history {snapshot['next_cursor']}")
    return "\n".join(lines)


def format_funding_timeline(snapshot: dict[str, Any]) -> str:
    if snapshot.get("complete") is not True:
        return "История не подтверждена. Сведения о текущем статусе и зачислении недоступны."
    row = snapshot["request"]
    lines = ["История конкретного запроса", f"Запрос {row['request_id']}",
             f"{row['provider']} · {row['amount_minor']} минимальных единиц {row['currency']}",
             f"Текущая локальная версия: {row['version']} · {row['status']}."]
    if row["request_kind"] == "planning_only":
        lines.append("Это локальный план; он не подтверждает платёж, допустимость суммы или зачисление.")
    elif row["status"] == "credited":
        lines.append("Подтверждение зачисления ранее зафиксировано точным доказательством; это не новая проверка провайдера.")
    else:
        lines.append("Зачисление не подтверждено; если уже был переход в кабинет, не оплачивайте повторно без сверки.")
    for item in snapshot["items"]:
        lines.append(f"v{item['version']} · {item['observed_at']} · {item['status']} — {_HISTORY_REASON_LABELS[item['reason']]}")
    if snapshot["next_version"] is not None:
        lines.append(f"Следующая страница: /adfunding timeline {row['request_id']} {snapshot['next_version']}")
    lines.append("Лимит расходов не изменён. История не создаёт платежи и не выполняет запросы к площадке.")
    return "\n".join(lines)


def format_funding_attention(snapshot: dict[str, Any]) -> str:
    lines = [f"Незавершённые запросы пополнения: {snapshot['count']} (зачисление пока не подтверждено).",
             "Не оплачивайте повторно до проверки в официальном кабинете. Баланс сам по себе не доказывает зачисление."]
    for row in snapshot["items"]:
        if row.get("complete") is False:
            lines.append("История не подтверждена; зачисление неизвестно.")
        else:
            lines.append(f"{row['provider']} · {row['amount_minor']} минимальных единиц {row['currency']} · {row['status']}")
        lines.append(f"/adfunding status {row['request_id']}")
        lines.append(f"/adfunding timeline {row['request_id']}")
    if not snapshot["items"]:
        lines.append("На этой странице незавершённых запросов нет.")
    if snapshot["next_cursor"] is not None:
        lines.append(f"Следующая страница: /adfunding attention {snapshot['next_cursor']}")
    return "\n".join(lines)


def format_funding_view(snapshot: dict[str, Any], *, include_urls: bool = True) -> str:
    lines = ["💳 Баланс и пополнение рекламы", "",
             "Деньги перечисляются непосредственно рекламной площадке. Бюджет расходов не меняется."]
    for row in snapshot["providers"]:
        observed = row["balance"]
        if observed and observed.get("state") in {"OBSERVED", "HISTORICAL_OBSERVATION"} and type(observed.get("amount_minor")) is int:
            minor = observed["amount_minor"]
            whole, fraction = divmod(abs(minor), 100)
            amount = ("-" if minor < 0 else "") + f"{whole}.{fraction:02d} {observed['currency']}"
            label = ("Проверенный номинальный баланс" if row["provider"] == "vk_ads" else "Проверенный баланс") if observed["state"] == "OBSERVED" else "Последний подтверждённый снимок"
            lines += ["", f"{row['title']}: {label}: {amount}.", f"Получено: {observed['observed_at']}."]
            if row["provider"] == "vk_ads" and type(observed.get("held_minor")) is int:
                from services.growth_autopilot_core import money_rub_from_minor
                lines.append("Удержано: " + money_rub_from_minor(observed["held_minor"]) + ". Не подтверждение суммы для расходования или пополнения.")
        else:
            lines += ["", f"{row['title']}: баланс неизвестен; валюта и способы оплаты не подтверждены."]
            if observed and observed.get("state") == "ACCOUNT_ID_CHANGED":
                lines.append("Идентификатор кабинета изменился. Нужна проверка владельцем.")
        lines.append("Кабинет настроен." if row["configured"] else "Кабинет не настроен.")
        identity = row.get("identity") or {}
        if identity.get("state") in {"RECENT_ACCOUNT_IDENTITY", "HISTORICAL_ACCOUNT_IDENTITY"}:
            lines.append(f"Валюта кабинета по подтверждённому снимку: {identity['account_currency']} ({identity['observed_at']}).")
            if not row.get("verified"):
                lines.append("Допустимые валюты и минимальная/максимальная сумма пополнения поставщиком не подтверждены.")
            if identity["state"] == "RECENT_ACCOUNT_IDENTITY" and not row.get("verified"):
                alias = "direct" if row["provider"] == "yandex_direct" else "vk"
                lines.append(f"Только локальный план: /adfunding plan {alias} СУММА {identity['account_currency']} minor.")
                if identity["account_currency"] == "RUB":
                    lines.append("Для RUB можно указать сумму в рублях без minor. Переход в общий кабинет, не счёт и не платёжная ссылка.")
        if row.get("verified") and row.get("currencies"):
            alias = "direct" if row["provider"] == "yandex_direct" else "vk"
            lines.append("Подтверждённые валюты запроса: " + ", ".join(row["currencies"]) + ".")
            lines.append(f"Подготовить локальный запрос: /adfunding request {alias} СУММА ВАЛЮТА minor.")
            lines.append("Сумма в минимальных единицах; для RUB также можно в рублях без minor.")
        if include_urls and row["official_cabinet_url"]:
            lines.append("Открыть официальный кабинет: " + row["official_cabinet_url"])
    if snapshot.get("depletion") is not None:
        lines.extend(_forecast_lines(snapshot["depletion"], dispatch_state=(snapshot.get("notification_preference") or {}).get("dispatch_state")))
    if snapshot.get("warning_policy") is not None:
        lines.extend(["", format_warning_policy(snapshot["warning_policy"])])
    if snapshot.get("notification_preference") is not None:
        lines.extend(["", format_notification_preference(snapshot["notification_preference"])])
    if snapshot.get("monitor") is not None:
        monitor = snapshot["monitor"]
        labels = {"DISABLED": "выключена", "NOT_AUTHORIZED": "нет актуального согласия", "AWAITING_CHECK": "ожидает первой проверки",
                  "STARTED": "начата, результат не подтверждён", "UNVERIFIED": "данные не подтверждены", "UNAVAILABLE": "сверка недоступна",
                  "RECORDED": "зафиксировано предупреждение", "ALREADY_RECORDED": "предупреждение уже зафиксировано",
                  "NOT_TRIGGERED": "условия предупреждения не наступили"}
        lines.append("Фоновая сверка Директа (не чаще раза в час): " + labels.get(monitor["state"], "недоступна") + ".")
        if monitor["hour_utc"]:
            lines.append("Час последней попытки UTC: " + monitor["hour_utc"] + ". Это не текущий баланс.")

    lines += ["", "MAX: отдельный рекламный баланс не создаётся.", "Автопополнение выключено.",
              "Автоматическое выставление счёта и зачисление недоступны до подтверждения финансового API.",
              "Доступно: /adfunding balance — проверка баланса Директа; /adfunding vk — номинальный баланс VK; /adfunding forecast — прогноз; /adfunding autopilot — неделя; /adfunding autopilot month — месяц (окна 24/168 ч); /adfunding experiments — зарегистрированные эксперименты; /adfunding direct-review month 168 — анализ прямых входов; /adfunding conversion-hub month — подготовленные события и реальные покупки отдельно; /adbudget — лимиты; /adfunding budget-notify — отдельное согласие на пороги бюджета.",
              "История запросов (последние 10): все записи — /adfunding history."]
    attention = snapshot.get("attention")
    if attention and attention["count"]:
        lines.insert(-1, f"Незавершённых запросов: {attention['count']}. Все, включая старые: /adfunding attention.")
    if not snapshot["history"]:
        lines.append("Нет записей.")
    for row in snapshot["history"]:
        if row.get("complete") is False:
            lines.append("История не подтверждена, статус и зачисление неизвестны.")
        else:
            lines.append(f"{row['provider']} · {row['amount_minor']} минимальных единиц {row['currency']} · {row['status']}")
            if row.get("request_kind") == "planning_only":
                lines.append("Локальная сумма; платёж не подтверждён.")
        lines.append(f"/adfunding status {row['request_id']}")
        lines.append(f"/adfunding timeline {row['request_id']}")
    return "\n".join(lines)
