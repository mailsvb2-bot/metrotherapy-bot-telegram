"""One admin view/confirmation contract over the existing shared budget owner.

No financial state, reservation or provider operation is owned by this module.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
from html import escape
from time import time
from typing import Any

from config.settings import settings

_MAX_MINOR = 10**12
_TTL = 300
_ROUTES = frozenset({"telegram", "vk", "max"})
_COMMAND = "/adbudget"


class BudgetAdminError(RuntimeError):
    """Safe generic UI error; never carries provider or credentials."""


def parse_amount(text: str) -> int:
    result = re.fullmatch(r"([0-9]{1,10})(?:[,.]([0-9]{1,2}))?", text.strip())
    if not result:
        raise BudgetAdminError("Введите сумму в рублях, например 5000 или 5000,50.")
    value = int(result[1]) * 100 + int((result[2] or "").ljust(2, "0"))
    if not 0 < value <= _MAX_MINOR:
        raise BudgetAdminError("Бюджет должен быть положительным; для блокировки используйте аварийную остановку.")
    return value


def require_access(actor: int, *, action: str = "read") -> None:
    from services.growth_autopilot import _require_provider_report
    from services.admin import is_platform_admin
    from services.growth_apply_gateway import require_campaign_operator

    _require_provider_report(actor)
    if action != "read":
        # A global pool is more sensitive than a single campaign. Scope-only
        # marketing staff cannot modify it.
        if not is_platform_admin(actor):
            raise PermissionError("Изменение общего бюджета доступно администратору.")
        require_campaign_operator(actor, "budget_change")


def read_snapshot(actor: int) -> dict[str, Any]:
    from services.growth_budget_reservations import read_budget_admin_snapshot

    require_access(actor)
    return read_budget_admin_snapshot()


def _rub(value: Any) -> str:
    if type(value) is not int:
        return "не подтверждено"
    sign = "-" if value < 0 else ""
    whole, kopecks = divmod(abs(value), 100)
    return f"{sign}{whole:,}".replace(",", " ") + (f",{kopecks:02d}" if kopecks else "") + " ₽"


def _policy(snapshot: dict[str, Any]) -> dict[str, Any]:
    policy = snapshot.get("policy")
    if (snapshot.get("available") is not True or not isinstance(policy, dict)
            or type(policy.get("version")) is not int or type(policy.get("weekly_limit_minor")) is not int
            or policy.get("currency") != "RUB"):
        raise BudgetAdminError("Бюджетная политика недоступна. Новые расходы не разрешены.")
    return policy


def _exposure(snapshot: dict[str, Any]) -> str:
    keys = ("confirmed_expenses_minor", "active_commitments_minor", "pending_reservations_minor",
            "available_minor", "active_reservations", "pending_without_reservation", "needs_reduction",
            "unverified_provider_sources")
    return hashlib.sha256(json.dumps({key: snapshot.get(key) for key in keys},
                                     sort_keys=True, default=str).encode()).hexdigest()[:16]


def _financial_lines(snapshot: dict[str, Any]) -> list[str]:
    return [
        f"Расходы недели (последняя подтверждённая сверка): {_rub(snapshot.get('confirmed_expenses_minor'))}",
        f"Обязательства по последней подтверждённой сверке: {_rub(snapshot.get('active_commitments_minor'))}",
        f"Неподтверждённый общий резерв (не дополнительный расход): {_rub(snapshot.get('pending_reservations_minor'))}",
        f"Доступно к новым обязательствам: {_rub(snapshot.get('available_minor'))}",
    ]


def _reduction_required(snapshot: dict[str, Any], new_limit: int) -> bool:
    spent, committed, reserve = (snapshot.get(key) for key in
                                 ("confirmed_expenses_minor", "active_commitments_minor", "pending_reservations_minor"))
    # Pending is the whole admitted envelope, not an incremental reservation.
    observed = spent + committed if type(spent) is int and type(committed) is int else None
    return ((observed is not None and observed > new_limit)
            or (type(reserve) is int and reserve > new_limit))



def format_snapshot(snapshot: dict[str, Any], *, view: str = "menu") -> str:
    try:
        policy = _policy(snapshot)
    except BudgetAdminError as exc:
        return "💰 Общий недельный бюджет\n" + str(exc)
    lines = ["💰 Общий недельный бюджет", f"{_rub(policy['weekly_limit_minor'])} · с НДС, все площадки",
             f"Версия {policy['version']} · {policy.get('timezone') or 'не подтверждено'}",
             f"Неделя с {snapshot.get('week_start') or 'не подтверждено'}; сверка {snapshot.get('observation_at') or 'не подтверждено'}",
             f"Месячный дополнительный предел: {_rub(policy.get('monthly_limit_minor'))} (не разрешение на расходы).",
             f"Расчётный резерв на шесть недель: {_rub(policy['weekly_limit_minor'] * 6)} (не бюджет для запуска).",
             f"Аварийная блокировка новых расходов: {'включена' if policy.get('emergency_stop') is True else 'выключена'}",
             *_financial_lines(snapshot)]
    if snapshot.get("needs_reduction") is True:
        lines.extend(["⚠️ Лимит ниже подтверждённых обязательств. Новые расходы заблокированы.",
                      "План сокращения: открыть список кампаний, сверить активные обязательства, подать заявки на остановку/снижение; "
                      "после подтверждённого внешнего результата повторно сверить бюджет."])
    providers = snapshot.get("unverified_provider_sources") or []
    if providers:
        lines.append("Источники без полной сверки: " + ", ".join(str(x) for x in providers))
    if view == "allocations":
        lines.append("Распределение — только явно зарегистрированные суммы:")
        allocations = snapshot.get("allocations")
        if not isinstance(allocations, list) or not allocations:
            lines.append("Подтверждённое распределение по площадкам отсутствует.")
        else:
            for row in allocations[:10]:
                lines.append(f"• {row.get('provider', 'unknown')}: {_rub(row.get('approved_limit_minor'))}")
    if view == "history":
        lines.append("История подтверждённых изменений (последние 10):")
        history = snapshot.get("history") or []
        if not history:
            lines.append("Нет подтверждённых изменений.")
        for row in history[:10]:
            lines.append(f"• v{row.get('version')} · {_rub(row.get('weekly_limit_minor'))} · "
                         f"блокировка {'вкл' if row.get('emergency_stop') else 'выкл'} · {row.get('changed_at') or 'дата неизвестна'}")
    if view == "expenses":
        lines.append("История расходов кабинетов требует фактических подтверждённых данных по каждому источнику; неизвестное не равно нулю.")
    lines.append("Локальная политика не останавливает уже запущенные показы. Не выполняет платных вызовов и не является банковским лимитом.")
    return "\n".join(lines)


def _encode(data: dict[str, Any]) -> str:
    secret = str(settings.BOT_TOKEN or "").strip()
    if not secret:
        raise BudgetAdminError("Подтверждение недоступно: отсутствует защищённая конфигурация.")
    body = base64.urlsafe_b64encode(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
    tag = hmac.new(secret.encode(), ("growth-budget-admin-v1:" + body).encode(), hashlib.sha256).hexdigest()[:32]
    return body + "." + tag


def _decode(token: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,400}\.[a-f0-9]{32}", token):
        raise BudgetAdminError("Подтверждение неверно или устарело.")
    try:
        body, _ = token.split(".", 1)
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if not isinstance(data, dict) or not hmac.compare_digest(token, _encode(data)):
            raise ValueError("invalid signature")
        return data
    except (ValueError, TypeError, UnicodeError):
        raise BudgetAdminError("Подтверждение неверно или устарело.") from None


def _pause_plan(actor: int) -> list[dict[str, Any]]:
    from services.growth_apply_gateway import preview_emergency_pause_candidates
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed

    try:
        return preview_emergency_pause_candidates(actor=actor)
    except (CampaignBlocked, CampaignUnconfirmed) as exc:
        raise BudgetAdminError(str(exc)) from None


def _pause_digest(plan: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _pause_preview(actor: int, route: str, policy: dict[str, Any]) -> tuple[str, str]:
    if policy.get("emergency_stop") is not True:
        raise BudgetAdminError("Сначала включите аварийную блокировку новых расходов.")
    plan = _pause_plan(actor)
    if not plan:
        raise BudgetAdminError("В подтверждённом разрешённом списке Директа нет кампаний в состоянии ON. Другие площадки и кампании не сверены.")
    lines = ["Остановка: заявки для всех подтверждённых активных кампаний разрешённого списка Директа.",
             *[f"• #{row['campaign_id']} · {escape(row['name']) if route == 'telegram' else row['name']}" for row in plan],
             "Подтверждение создаёт только отдельные заявки. Для каждой сохраняются согласование другим сотрудником и отдельное исполнение. Показы не остановятся сейчас."]
    token = _encode({"a": actor, "r": route, "v": policy["version"], "op": "pauseall", "h": _pause_digest(plan), "e": int(time()) + _TTL})
    return "\n".join(lines), token


def _confirm_pause_plan(actor: int, policy: dict[str, Any], data: dict[str, Any], token: str) -> dict[str, Any]:
    from services.growth_apply_gateway import create_campaign_change, GrowthApplyGatewayUnavailable
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed

    if policy.get("emergency_stop") is not True:
        raise BudgetAdminError("Сначала включите аварийную блокировку новых расходов.")
    plan = _pause_plan(actor)
    if _pause_digest(plan) != data.get("h") or not plan:
        raise BudgetAdminError("Список активных кампаний изменился. Откройте свежий предварительный расчёт.")
    submission = "stop-all:" + hashlib.sha256(token.encode()).hexdigest()[:32]
    created: list[tuple[int, int, str]] = []
    for row in plan:
        try:
            # Canonical per-campaign owner rechecks actor, current provider target,
            # exact preview and policy. This is only a local request, not execution.
            if _policy(read_snapshot(actor))["version"] != policy["version"]:
                raise BudgetAdminError("Аварийная политика изменилась.")
            request = create_campaign_change(action="campaign_pause", campaign_id=row["campaign_id"],
                                             actor=actor, submission_id=submission, reviewed_control=row)
            created.append((row["campaign_id"], int(request["id"]), str(request.get("status") or "unknown")))
        except (CampaignBlocked, CampaignUnconfirmed, GrowthApplyGatewayUnavailable):
            break
        except (BudgetAdminError, sqlite3.Error, OSError):
            break
    # Never repeat a possibly recorded request automatically; expose the
    # unfinished part and direct the owner to the existing journal.
    return {"pause_requests": created, "pause_remaining": [r["campaign_id"] for r in plan[len(created):]]}


def format_confirmation_result(result: dict[str, Any]) -> str:
    if "pause_requests" not in result:
        return "✅ Политика сохранена, повторное чтение подтверждено.\n\n" + format_snapshot(result)
    rows = result["pause_requests"]
    lines = ["Заявки на остановку Директа:", *[f"• Кампания #{cid}: заявка #{rid} · {status}" for cid, rid, status in rows]]
    if result["pause_remaining"]:
        lines.append("Не подтверждена запись заявок для: " + ", ".join(f"#{cid}" for cid in result["pause_remaining"]) + ". Проверьте журнал, не повторяйте автоматически.")
    lines.append("Показы не остановлены этим действием. Откройте журнал заявок для отдельного согласования и исполнения.")
    return "\n".join(lines)


def make_preview(actor: int, route: str, *, action: str, amount: int | None = None) -> tuple[str, str]:
    if route not in _ROUTES or action not in {"set", "stop", "unblock", "pauseall"}:
        raise BudgetAdminError("Неизвестная операция.")
    require_access(actor, action=action)
    snapshot = read_snapshot(actor)
    policy = _policy(snapshot)
    if action == "pauseall":
        return _pause_preview(actor, route, policy)
    old = policy["weekly_limit_minor"]
    if action == "set":
        if type(amount) is not int or not 0 < amount <= _MAX_MINOR or amount == old:
            raise BudgetAdminError("Новый бюджет должен быть положительным и отличаться от текущего.")
        desired = amount
    else:
        if bool(policy.get("emergency_stop")) == (action == "stop"):
            raise BudgetAdminError("Политика уже находится в запрошенном состоянии.")
        desired = old
    title = {"set": f"Общий недельный бюджет: {_rub(old)} → {_rub(desired)} (с НДС)",
             "stop": "Включить аварийную блокировку новых расходов",
             "unblock": "Снять локальную аварийную блокировку (не возобновление показов)"}[action]
    lines = ["Предварительный расчёт · версия " + str(policy["version"]), title, *_financial_lines(snapshot)]
    if type(snapshot.get("available_minor")) is int and action == "set":
        projected = max(0, int(snapshot["available_minor"]) + desired - old)
        lines.append("Расчёт доступного остатка после изменения (при неизменных обязательствах): " + _rub(projected))
    if _reduction_required(snapshot, desired):
        lines.append("⚠️ Новый лимит ниже подтверждённых обязательств. Новые расходы будут заблокированы; нужна сверка и заявки на сокращение.")
    elif snapshot.get("available_minor") is None:
        lines.append("⚠️ Расходы не подтверждены полностью. Новые рекламные расходы не разрешаются.")
    lines.append("Подтверждение изменяет только локальную политику. Не запускает, не останавливает и не увеличивает бюджет внешней кампании.")
    token = _encode({"a": actor, "r": route, "v": policy["version"], "op": action,
                     "n": desired, "x": _exposure(snapshot), "e": int(time()) + _TTL})
    return "\n".join(lines), token


def confirm(actor: int, route: str, token: str) -> dict[str, Any]:
    from services.growth_budget_reservations import change_budget_policy, BudgetAdmissionBlocked

    data = _decode(token)
    if (data.get("a") != actor or data.get("r") != route or type(data.get("e")) is not int
            or not int(time()) < data["e"] <= int(time()) + _TTL
            or data.get("op") not in {"set", "stop", "unblock", "pauseall"}):
        raise BudgetAdminError("Подтверждение неверно или устарело.")
    action = data["op"]
    require_access(actor, action=action)
    snapshot = read_snapshot(actor)
    policy = _policy(snapshot)
    if policy["version"] != data.get("v") or (action in {"set", "unblock"} and _exposure(snapshot) != data.get("x")):
        raise BudgetAdminError("Бюджет или обязательства изменились. Откройте свежий предварительный расчёт.")
    if action == "pauseall":
        return _confirm_pause_plan(actor, policy, data, token)
    # A monotonic local stop may proceed despite a changed exposure snapshot:
    # the exact policy version, actor, route and expiry still must match.
    try:
        result = change_budget_policy(expected_version=policy["version"], actor_id=actor,
                                      weekly_limit_minor=data["n"] if action == "set" else None,
                                      emergency_stop=(action == "stop") if action != "set" else None)
    except BudgetAdmissionBlocked:
        raise BudgetAdminError("Политика не изменена: требуется повторная сверка и подтверждение.") from None
    observed = _policy(result)
    if (observed["version"] != policy["version"] + 1
            or observed["weekly_limit_minor"] != data["n"]
            or (action != "set" and observed.get("emergency_stop") is not (action == "stop"))):
        raise BudgetAdminError("Результат сохранения не подтверждён. Откройте состояние политики; не повторяйте операцию автоматически.")
    return result
