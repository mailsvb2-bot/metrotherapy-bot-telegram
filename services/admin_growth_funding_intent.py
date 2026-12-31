"""Private administrative command adapter for the existing funding request owner.

The input never specifies an account/URL; only configured cabin identities and
fresh provider capabilities can authorize an informational local request.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from typing import Any

from services import growth_funding_requests as funding
from services.growth_funding_account import official_cabinet_url

_PROVIDERS = {"direct": ("yandex_direct", "GROWTH_YANDEX_CLIENT_LOGIN"),
              "vk": ("vk_ads", "GROWTH_VK_ADS_ACCOUNT_ID")}
_ROUTES = {"telegram", "vk", "max"}
_HELP = ("Формат: /adfunding request direct 500,00 RUB или /adfunding request vk 50000 RUB minor. "
         "Для валют без подтверждённого формата используйте целое число в минимальных единицах с minor. "
         "Оплата только на официальной площадке; бюджет не меняется.")
_COMMANDS = {"autopilot-mode", "request", "confirm", "status", "cancel", "verify", "policy", "notify", "budget-notify", "plan", "plan-confirm", "attention", "history", "timeline"}
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def funding_funnel_period(text: str) -> str | None:
    match = re.fullmatch(r"/adfunding funnel(?: (today|week|month|all))?", text)
    return (match.group(1) or "week") if match else None


def funding_conversion_hub_period(text: str) -> str | None:
    match = re.fullmatch(r"/adfunding conversion-hub(?: (today|week|month|all))?", text)
    return (match.group(1) or "week") if match else None


def funding_direct_review_parameters(text: str) -> tuple[str, int, int] | None:
    match = re.fullmatch(r"/adfunding direct-review (today|week|month|all) (24|168)(?: ([0-9]{1,4}))?", text)
    if not match:
        return None
    page = int(match.group(3) or "0")
    return (match.group(1), int(match.group(2)), page) if page < 2000 else None


def funding_creative_review_parameters(text: str) -> tuple[str, int, int] | None:
    match = re.fullmatch(r"/adfunding creative-review (today|week|month|all) (24|168)(?: ([0-9]{1,4}))?", text)
    if not match:
        return None
    page = int(match.group(3) or "0")
    return (match.group(1), int(match.group(2)), page) if page < 2000 else None


def funding_experiment_catalog_cursor(text: str) -> int | None:
    match = re.fullmatch(r"/adfunding experiments(?: ([1-9][0-9]{0,17}))?", text)
    return int(match.group(1) or "0") if match else None


def funding_experiment_parameters(text: str) -> tuple[str,str,int,int] | None:
    match=re.fullmatch(r"/adfunding experiment (mtexp_[a-f0-9]{20}) (today|week|month|all) (24|168)(?: ([0-9]{1,4}))?",text)
    if not match:
        return None
    page=int(match.group(4) or "0")
    return (match.group(1),match.group(2),int(match.group(3)),page) if page<2000 else None


def funding_experiment_action_parameters(text: str) -> tuple[tuple[str, str, int, int], str | None] | None:
    match = re.fullmatch(r"/adfunding (experiment-actions|experiment-action) (mtexp_[a-f0-9]{20}) (today|week|month|all) (24|168)(?: ([0-9]{1,4}|ga:h[a-f0-9]{16}))?", text)
    if not match:
        return None
    action, experiment, period, horizon, token = match.groups()
    if action == "experiment-action":
        if token is None or not token.startswith("ga:h"):
            return None
        return (experiment, period, int(horizon), 0), token
    if token is not None and not token.isdigit():
        return None
    page = int(token or "0")
    return ((experiment, period, int(horizon), page), None) if page < 2000 else None


def funding_autopilot_period(text: str) -> str | None:
    return {"/adfunding autopilot": "week", "/adfunding autopilot week": "week",
            "/adfunding autopilot month": "month"}.get(text)


def is_intent_command(text: str) -> bool:
    parts = text.split(maxsplit=2)
    return len(parts) >= 2 and parts[0] == "/adfunding" and parts[1] in _COMMANDS


def is_owner_funding_read(text: str) -> bool:
    parts = text.split(maxsplit=2)
    return (text in {"/adfunding", "/adfunding balance", "/adfunding forecast", "/adfunding vk"}
            or len(parts) >= 2 and parts[0] == "/adfunding" and parts[1] in {"autopilot-mode", "status", "attention", "history", "timeline"})


def _amount(value: str, currency: str, unit: str) -> int:
    if unit == "minor":
        if not re.fullmatch(r"[0-9]{1,14}", value):
            raise ValueError(_HELP)
        minor = int(value)
    elif currency == "RUB" and unit == "":
        match = re.fullmatch(r"([0-9]{1,12})(?:[,.]([0-9]{1,2}))?", value)
        if not match:
            raise ValueError(_HELP)
        minor = int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))
    else:
        raise ValueError(_HELP)
    if not 0 < minor < 10**14:
        raise ValueError(_HELP)
    return minor


def _key(route: str, source_id: str) -> str:
    if route not in _ROUTES or not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,180}", source_id):
        raise ValueError("Нет проверенного идентификатора команды. Откройте свежий личный чат.")
    return "funding-ui-" + hashlib.sha256(f"{route}:{source_id}".encode()).hexdigest()


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def native_source_id(platform: str, payload: dict[str, Any], external: str) -> str:
    """Called only after the native adapter verifies private actor and raw text."""
    if platform == "vk":
        message = _dict(_dict(payload.get("object")).get("message"))
        value = message.get("id")
        kind = "id"
        if type(value) is not int or value <= 0:
            value = message.get("conversation_message_id")
            kind = "cmid"
        if type(value) is not int or value <= 0:
            return ""
        value = f"{kind}:{value}"
    elif platform == "max":
        message = _dict(payload.get("message"))
        value = _dict(message.get("body")).get("mid")
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,120}", value):
            return ""
    else:
        return ""
    return f"{external}:{value}"


def _result(row: dict[str, Any]) -> str:
    status = row["status"]
    identifier = row["request_id"]
    text = (f"Запрос {identifier}\nСумма: {row['amount_minor']} минимальных единиц {row['currency']}.\n"
            f"Статус: {status}.\nЛимит расходов не изменён.\n/adfunding timeline {identifier}")
    token = row.get("confirmation_token")
    if row.get("request_kind") == "planning_only":
        text += "\nЭто только локальный план суммы. Площадка не подтвердила допустимость суммы, счёт или платёж; зачисление не проверено."
        if status == "planning_local_only" and token:
            text += f"\nПодтвердите только переход: /adfunding plan-confirm {identifier} {token}"
        elif status == "planning_handoff_local_only" and row.get("official_cabinet_url") == official_cabinet_url(row["provider"]):
            text += "\nОфициальный кабинет (не платёжная ссылка): " + row["official_cabinet_url"]
        if status in {"planning_local_only", "planning_handoff_local_only"}:
            text += f"\nОтмена только записи плана: /adfunding cancel {identifier}"
        return text
    if status == "validated" and token:
        text += ("\nЭто только локальный запрос, не выставленный счёт и не платёж.\n"
                 f"Подтвердите переход: /adfunding confirm {identifier} {token}\n"
                 f"Отмена запроса: /adfunding cancel {identifier}")
    elif status in {"manual_provider_payment_required", "awaiting_payment"}:
        url = row.get("manual_provider_url")
        if url == official_cabinet_url(row["provider"]):
            text += "\nОплата непосредственно в официальном кабинете: " + url
        text += f"\nПосле оплаты доступна сверка: /adfunding verify {identifier}\nОплата пока не подтверждена."
    elif status == "credited":
        text += "\nЗачисление подтверждено точным ответом рекламной площадки."
    elif status in {"reconciliation_required", "verification_pending"}:
        text += "\nПодтверждения зачисления нет. Не создавайте повторную оплату до сверки."
    return text


def execute_intent(actor_id: int, route: str, text: str, source_id: str = "", *, private_recipient: str = "") -> str:
    """Dispatch an owner request, with no independent storage or payment path."""
    try:
        funding._actor(actor_id)
        parts = text.split()
        if not is_intent_command(text):
            return _HELP
        op = parts[1]
        if op == "autopilot-mode":
            from services.growth_autopilot_policy import change_policy, format_policy, read_policy
            if len(parts) == 2:
                return format_policy(read_policy())
            if len(parts)!=4 or parts[2] not in {"off","analytics","recommend"} or not re.fullmatch(r"[0-9]{1,12}",parts[3]):
                return "Откройте /adfunding autopilot-mode; нужен поддерживаемый режим и актуальная версия."
            return format_policy(change_policy(actor_id,mode=parts[2].upper(),expected_version=int(parts[3])))
        if op == "budget-notify":
            from services.growth_budget_notifications import change_preference, format_preference, read_preference
            if len(parts) == 2:
                return format_preference(read_preference(actor_id))
            if len(parts) != 5 or parts[2] not in {"on", "off"} or not re.fullmatch(r"[0-9]{1,12}", parts[3]):
                return "Откройте /adfunding budget-notify; нужен актуальный кабинет и версия."
            return format_preference(change_preference(actor_id, enabled=parts[2] == "on", expected_version=int(parts[3]),
                account_tag=parts[4], platform=route, private_recipient=private_recipient, source_id=source_id))
        if op == "history":
            from services.admin_growth_funding_ui import format_funding_history_page
            if len(parts) == 2 or (len(parts) == 3 and _UUID.fullmatch(parts[2])):
                return format_funding_history_page(funding.read_funding_history_page(
                    actor_id=actor_id, cursor=parts[2] if len(parts) == 3 else None))
            return "Откройте /adfunding history или используйте следующую страницу из ответа."
        if op == "timeline":
            from services.admin_growth_funding_ui import format_funding_timeline
            if (len(parts) in (3, 4) and _UUID.fullmatch(parts[2])
                    and (len(parts) == 3 or re.fullmatch(r"[1-9][0-9]{0,18}", parts[3]))):
                before = int(parts[3]) if len(parts) == 4 else None
                if before is not None and before >= 2**63:
                    raise ValueError(_HELP)
                return format_funding_timeline(funding.read_funding_timeline(
                    actor_id=actor_id, request_id=parts[2], before_version=before))
            return "Откройте /adfunding history и выберите историю конкретного запроса."
        if op == "attention":
            from services.admin_growth_funding_ui import format_funding_attention
            if len(parts) == 2 or (len(parts) == 3 and _UUID.fullmatch(parts[2])):
                return format_funding_attention(funding.read_funding_attention(actor_id=actor_id,
                    cursor=parts[2] if len(parts) == 3 else None))
            return "Откройте /adfunding attention или используйте следующую страницу из ответа."
        if op == "notify":
            from services.admin_growth_funding_ui import format_notification_preference
            from services.growth_funding_notification_preference import change_notification_preference, read_notification_preference
            if len(parts) == 2:
                return format_notification_preference(read_notification_preference(actor_id))
            if len(parts) != 5 or parts[2] not in {"on", "off"} or not re.fullmatch(r"[0-9]{1,12}", parts[3]):
                return "Откройте /adfunding notify; нужен актуальный кабинет и версия."
            try:
                preference = change_notification_preference(actor_id, enabled=parts[2] == "on",
                    expected_version=int(parts[3]), account_tag=parts[4], platform=route,
                    private_recipient=private_recipient, source_id=source_id)
            except ValueError:
                return "Настройки не изменены: проверьте личный чат, кабинет и версию в /adfunding notify."
            return format_notification_preference(preference)
        if op == "policy":
            from services.admin_growth_funding_ui import format_warning_policy
            from services.growth_funding_warnings import change_warning_policy, read_warning_policy
            if len(parts) == 2:
                return format_warning_policy(read_warning_policy(actor_id))
            if len(parts) != 6 or not re.fullmatch(r"[0-9]{1,12}", parts[4]):
                return "Откройте /adfunding policy; нужен актуальный кабинет и версия."
            try:
                policy = change_warning_policy(actor_id, mode=parts[2],
                    threshold_minor=None if parts[3] == "off" else _amount(parts[3], "RUB", ""),
                    expected_version=int(parts[4]), account_tag=parts[5])
            except ValueError:
                return "Настройки не изменены: проверьте сумму, кабинет и версию в /adfunding policy."
            return format_warning_policy(policy)
        if op == "plan" and len(parts) in (5, 6) and parts[2] in _PROVIDERS and re.fullmatch(r"[A-Z]{3}", parts[4]):
            provider, env = _PROVIDERS[parts[2]]
            account = os.getenv(env, "").strip()
            row = funding.prepare_funding_plan(actor_id=actor_id, provider=provider, account_id=account,
                amount_minor=_amount(parts[3], parts[4], parts[5] if len(parts) == 6 else ""),
                currency=parts[4], idempotency_key=_key(route, source_id))
        elif op == "plan-confirm" and len(parts) == 4 and _UUID.fullmatch(parts[2]) and _TOKEN.fullmatch(parts[3]):
            row = funding.confirm_funding_plan(actor_id=actor_id, request_id=parts[2], confirmation_token=parts[3])
        elif op == "request" and len(parts) in (5, 6):
            if parts[2] not in _PROVIDERS or not re.fullmatch(r"[A-Z]{3}", parts[4]):
                raise ValueError(_HELP)
            provider, env = _PROVIDERS[parts[2]]
            account = os.getenv(env, "").strip()
            if not account:
                return "Кабинет не настроен. Оплата доступна только в официальном кабинете."
            unit = parts[5] if len(parts) == 6 else ""
            amount = _amount(parts[3], parts[4], unit)
            try:
                row = funding.prepare_funding_request(actor_id=actor_id, provider=provider, account_id=account,
                    amount_minor=amount, currency=parts[4], idempotency_key=_key(route, source_id))
            except funding.FundingRequestBlocked:
                return ("Локальный запрос не подтверждён: проверьте возможности кабинета или незавершённый запрос. "
                        "Никакого счёта или платежа не создано. Официальный кабинет: " + official_cabinet_url(provider))
        elif op == "confirm" and len(parts) == 4 and _UUID.fullmatch(parts[2]) and _TOKEN.fullmatch(parts[3]):
            row = funding.confirm_funding_request(actor_id=actor_id, request_id=parts[2], confirmation_token=parts[3])
        elif len(parts) == 3 and _UUID.fullmatch(parts[2]) and op in {"status", "cancel", "verify"}:
            owner = {"status": funding.read_funding_request, "cancel": funding.cancel_funding_request,
                     "verify": funding.verify_funding_request}[op]
            row = owner(actor_id=actor_id, request_id=parts[2])
        else:
            return _HELP
        funding._actor(actor_id)
        return _result(row)
    except PermissionError:
        return "Нет права на это действие."
    except (funding.FundingRequestBlocked, sqlite3.Error, OSError):
        return "Запрос недоступен. Ни платёж, ни изменение бюджета не подтверждены."
    except ValueError:
        return _HELP
