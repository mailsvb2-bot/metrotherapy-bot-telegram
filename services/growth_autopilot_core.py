from __future__ import annotations

import hashlib
from datetime import date, timedelta
import json
import re
from typing import Any

SAFE_AUTOPILOT_MODE = "read_only_plan_only"


def safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def safe_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def pct(part: int, whole: int) -> float | None:
    if int(whole or 0) <= 0:
        return None
    return round(float(part) * 100.0 / float(whole), 1)


def money_rub_from_minor(amount_minor: int | float | None) -> str:
    value = safe_int(amount_minor)
    rubles, kopecks = divmod(abs(value), 100)
    sign = "-" if value < 0 else ""
    return f"{sign}{rubles},{kopecks:02d} ₽" if kopecks else f"{sign}{rubles} ₽"


def parse_ad_spend_to_minor(value: Any) -> int | None:
    """Parse existing human-entered ad_spend labels into minor units.

    This is compatibility parsing for manual marketing evidence, not accounting.
    """

    text = str(value or "").strip().lower()
    if not text:
        return None
    normalized = text.replace("рублей", "rub").replace("руб.", "rub").replace("руб", "rub")
    match = re.search(r"(\d+(?:[\s_.]\d{3})*(?:[,.]\d{1,2})?|\d+)", normalized)
    if not match:
        return None
    number = match.group(1).replace(" ", "").replace("_", "")
    if "," in number:
        number = number.replace(".", "").replace(",", ".")
    elif number.count(".") == 1 and len(number.split(".")[-1]) == 3:
        number = number.replace(".", "")
    try:
        rub = float(number)
    except ValueError:
        return None
    if rub < 0:
        return None
    return int(round(rub * 100))


def data_gaps(*, ad_links: dict[str, Any], payments: dict[str, Any], funnel: dict[str, Any]) -> list[str]:
    gaps: list[str] = []
    if ad_links.get("evidence_available") is False:
        gaps.append("Реестр рекламных ссылок недоступен; число ссылок и ручные расходы неизвестны.")
    elif ad_links.get("complete") is False:
        gaps.append("Реестр рекламных ссылок показан частично; общие расходы неизвестны.")
    elif safe_int(ad_links.get("links")) == 0:
        gaps.append("Нет рекламных tracking-ссылок: невозможно связать канал/кампанию/креатив с оплатой.")
    if ad_links.get("complete") is not False and safe_int(ad_links.get("without_spend")) > 0:
        gaps.append("Есть рекламные ссылки без расхода: CAC/ROMI будут неполными.")
    if funnel.get("evidence_available") is False:
        gaps.append("Часть общих событий недоступна: рекомендации по этим счётчикам отключены.")
    elif safe_int(funnel.get("start_users")) == 0:
        gaps.append("Нет /start-событий за период: click→start и start→payment пока не считаются.")
    if str(payments.get("status_source")) in {"missing_table", "error"}:
        gaps.append("Платёжная таблица недоступна для Growth Autopilot snapshot.")
    if safe_int(payments.get("unverified_count")) or safe_int(payments.get("refund_review_count")):
        gaps.append("Есть оплаты с неизвестным статусом/валютой или незавершённой сверкой возврата. Масштабирование не рекомендуется.")
    return gaps


def data_confidence(*, ad_links: dict[str, Any], payments: dict[str, Any], funnel: dict[str, Any]) -> str:
    gaps = data_gaps(ad_links=ad_links, payments=payments, funnel=funnel)
    if len(gaps) >= 3:
        return "low"
    if gaps:
        return "medium"
    return "high"


def recommendation(
    *,
    priority: str,
    kind: str,
    title: str,
    evidence: list[str],
    action: str,
    confidence: str,
    risk: str = "low",
) -> dict[str, Any]:
    return {
        "priority": priority,
        "kind": kind,
        "title": title,
        "evidence": evidence,
        "recommended_action": action,
        "confidence": confidence,
        "risk": risk,
        "apply_mode": "manual_review_required",
        "autopilot_can_apply_now": False,
    }


def _paid_users_from_snapshot(*, funnel: dict[str, Any], payments: dict[str, Any]) -> int:
    if "paid_users" in funnel:
        return safe_int(funnel.get("paid_users"))
    if "paid_users" in payments:
        return safe_int(payments.get("paid_users"))
    return safe_int(payments.get("payments"))



def budget_admission_context(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Project the existing canonical budget owner, without treating it as cash."""
    def nonnegative(value: Any) -> int | None:
        return value if type(value) is int and 0 <= value < 2**63 else None
    policy = snapshot.get("policy")
    valid = (snapshot.get("available") is True and isinstance(policy, dict)
             and policy.get("currency") == "RUB" and type(policy.get("version")) is int
             and type(policy.get("emergency_stop")) is bool and nonnegative(policy.get("weekly_limit_minor")) is not None
             and policy["weekly_limit_minor"] > 0)
    result = {"state": "POLICY_UNAVAILABLE", "weekly_limit_minor": None,
              "confirmed_expenses_minor": None, "active_commitments_minor": None,
              "pending_reservations_minor": None, "available_minor": None, "generation_limit_minor": None,
              "observation_at": None, "observation_scope": None, "thresholds": {}, "autopilot_can_apply_now": False}
    if not valid:
        return result
    for key in ("confirmed_expenses_minor", "active_commitments_minor", "pending_reservations_minor"):
        result[key] = nonnegative(snapshot.get(key))
    result["weekly_limit_minor"] = policy["weekly_limit_minor"]
    limits = snapshot.get("local_limits")
    result["generation_limit_minor"] = nonnegative(limits.get("generation")) if isinstance(limits, dict) else None
    result["observation_at"] = snapshot.get("observation_at")
    result["observation_scope"] = snapshot.get("observation_scope")
    result["thresholds"] = snapshot.get("thresholds") or {}
    outstanding, unreserved = nonnegative(snapshot.get("active_reservations")), nonnegative(snapshot.get("pending_without_reservation"))
    available = nonnegative(snapshot.get("available_minor"))
    if policy["emergency_stop"]:
        result["state"] = "EMERGENCY_STOP"
    elif snapshot.get("needs_reduction") is True:
        result["state"] = "REDUCTION_NEEDED"
    elif outstanding is None or unreserved is None or outstanding or unreserved:
        result["state"] = "RECONCILIATION_REQUIRED"
    elif (available is None or result["observation_scope"] != "CURRENT_BINDING" or snapshot.get("unverified_provider_sources") or snapshot.get("needs_reduction") is not False
            or result["confirmed_expenses_minor"] is None or result["active_commitments_minor"] is None
            or result["pending_reservations_minor"] != 0 or not isinstance(result["observation_at"], str)
            or available != max(0, result["weekly_limit_minor"]-result["confirmed_expenses_minor"]-result["active_commitments_minor"])):
        result["state"] = "EVIDENCE_UNAVAILABLE"
    else:
        result["available_minor"] = available
        result["state"] = "EXHAUSTED" if available == 0 else "LOCAL_HEADROOM"
    return result


_BUDGET_ACTIONS = {
    "POLICY_UNAVAILABLE": ("Нет подтверждённой бюджетной политики", "Проверить настройки общего бюджета. Новые расходные действия не рекомендованы."),
    "EMERGENCY_STOP": ("Новые рекламные расходы заблокированы", "Не запускать и не возобновлять кампании. Проверить фактическое состояние площадок."),
    "REDUCTION_NEEDED": ("Последняя сверка/резерв превышает локальный лимит", "Проверить обязательства и запросить снижение или остановку через Guarded Apply."),
    "RECONCILIATION_REQUIRED": ("Есть неподтверждённые операции или резерв неизвестен", "Сверить предыдущую операцию с площадкой. Не повторять её и не масштабировать."),
    "EVIDENCE_UNAVAILABLE": ("Доступный рекламный лимит не подтверждён", "Сверить расходы и обязательства всех подключённых площадок, не считать неизвестные расходы нулём."),
    "EXHAUSTED": ("Локальный лимит исчерпан", "Не создавать новых расходных обязательств. Пополнение кабинета не увеличивает бюджет."),
}


def format_budget_admission_context(context: dict[str, Any]) -> list[str]:
    def money(value: Any) -> str:
        return money_rub_from_minor(value) if type(value) is int else "не подтверждено"
    state = context.get("state")
    title = ("Локальное свободное ограничение, не разрешение на расходы" if state == "LOCAL_HEADROOM"
             else _BUDGET_ACTIONS.get(state, _BUDGET_ACTIONS["POLICY_UNAVAILABLE"])[0])
    from services.growth_budget_reservations import budget_observation_scope_label, format_budget_thresholds
    return ["💳 Ограничения рекламного бюджета", title + ".",
            "— недельный лимит с НДС: " + money(context.get("weekly_limit_minor")),
            "— расходы по последней сверке: " + money(context.get("confirmed_expenses_minor")),
            "— действующие обязательства по сверке: " + money(context.get("active_commitments_minor")),
            "— неподтверждённый общий резерв (не дополнительный расход): " + money(context.get("pending_reservations_minor")),
            "— доступно для новых обязательств в локальном расчёте: " + money(context.get("available_minor")),
            "— раздельный лимит генерации: " + money(context.get("generation_limit_minor")),
            "— сверка: " + str(context.get("observation_at") or "не подтверждена"),
            "Статус сведений: " + budget_observation_scope_label(context.get("observation_scope")) + ".",
            format_budget_thresholds(context.get("thresholds") or {}),
            "Рекламный лимит не является балансом, платёжной операцией или разрешением на генерацию."]



def diagnose_growth_snapshot(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    funnel = dict(snapshot.get("funnel") or {})
    payments = dict(snapshot.get("payments") or {})
    ad_links = dict(snapshot.get("ad_links") or {})
    access = dict(snapshot.get("access_alerts") or {})
    dq = dict(snapshot.get("data_quality") or {})

    recs: list[dict[str, Any]] = []
    confidence = str(dq.get("confidence") or "low")

    access_count = safe_int(access.get("count"))
    if access_count > 0:
        recs.append(recommendation(
            priority="red",
            kind="payment_access_guard",
            title="Деньги есть, но выполнение покупки требует сверки",
            evidence=[f"Подтверждённых оплат без подтверждения выполнения: {access_count}"],
            action="Сначала проверить выдачу доступа. Пока не масштабировать рекламу по этому периоду.",
            confidence="high",
            risk="high",
        ))

    budget = snapshot.get("budget_readiness")
    if isinstance(budget, dict) and budget.get("state") in _BUDGET_ACTIONS:
        state = budget["state"]
        title, action = _BUDGET_ACTIONS[state]
        recs.append(recommendation(priority="red", kind="advertising_budget_guard", title=title,
            evidence=["Бюджетное состояние: " + state, "Новый расход не разрешён"],
            action=action, confidence="high", risk="high"))

    if isinstance(budget, dict) and budget.get("state") == "LOCAL_HEADROOM":
        levels = budget.get("thresholds") or {}
        spent_band, allocated_band = levels.get("spent_band"), levels.get("allocated_band")
        if (type(spent_band) is int and type(allocated_band) is int and max(spent_band, allocated_band) >= 80
                and type(levels.get("spent_percent")) is int and type(levels.get("allocated_percent")) is int):
            recs.append(recommendation(priority="yellow", kind="advertising_budget_threshold",
                title="Приближается недельный рекламный лимит", evidence=[f"Расходы: {levels['spent_percent']}%; с обязательствами: {levels['allocated_percent']}%"],
                action="Сверить расходы и обязательства; не увеличивать лимит автоматически.", confidence="high", risk="medium"))

    if ad_links.get("complete") is not False and (safe_int(ad_links.get("links")) == 0 or safe_int(ad_links.get("without_spend")) > 0):
        recs.append(recommendation(
            priority="yellow",
            kind="data_quality",
            title="Закрыть дыры в рекламной разметке",
            evidence=[
                f"tracking-ссылок: {safe_int(ad_links.get('links'))}",
                f"без расхода: {safe_int(ad_links.get('without_spend'))}",
            ],
            action="Создавать все кампании через рекламные ссылки и вносить расход/креатив. Без этого CAC/ROMI будут слепыми.",
            confidence="high",
        ))

    start_users = safe_int(funnel.get("start_users"))
    demo_sent = safe_int(funnel.get("demo_sent_users"))
    demo_ack = safe_int(funnel.get("demo_ack_users"))
    tariff_open = safe_int(funnel.get("tariff_open_users"))
    checkout_started = safe_int(funnel.get("payment_started_users"))
    paid = _paid_users_from_snapshot(funnel=funnel, payments=payments)
    revenue_minor = safe_int(payments.get("revenue_minor"))
    payment_truth = (payments.get("evidence_available") is not False
                     and not safe_int(payments.get("unverified_count"))
                     and not safe_int(payments.get("refund_review_count")))

    # Direct consent proves an observed start, not a website choice or an ad
    # impression/click. Keep its fixed-window denominator completely separate.
    direct = dict((snapshot.get("direct_entry") or {}).get("maturity") or {})
    if direct.get("complete") and direct.get("horizon_hours") == 24 and not access_count:
        for cohort in list(direct.get("items") or [])[:5]:
            starts = safe_int(cohort.get("mature_starts"))
            listened = safe_int(cohort.get("mature_demo_ack"))
            tariffs = safe_int(cohort.get("mature_tariff_open"))
            conversions = safe_int(cohort.get("mature_paid"))
            if starts < 20 or not all(0 <= count <= starts for count in (listened, tariffs, conversions)):
                continue
            label = f"{cohort['campaign']} / {cohort['creative']} / {cohort['platform']} (ссылка #{cohort['registered_link_id']})"
            evidence = [f"Подтверждённые прямые входы, первые 24 ч: {starts}",
                        f"Ручные подтверждения демо: {listened}; тарифы: {tariffs}; оплаты: {conversions}",
                        "Расход и CAC не подтверждены; сайта и кликов в знаменателе нет."]
            if listened * 100 < starts * 35:
                recs.append(recommendation(priority="yellow", kind="direct_demo_confirmation_review",
                    title=f"Проверить прямой пользовательский путь: {label}", evidence=evidence,
                    action="Проверить выбор времени, доставку и ручное подтверждение демо. Это наблюдение, не доказанная причина. Бюджет не менять.",
                    confidence="medium"))
            elif listened >= 10 and conversions < 3 and payment_truth and payments.get("evidence_available") is True:
                recs.append(recommendation(priority="yellow", kind="direct_offer_review",
                    title=f"Проверить предложение после прямого входа: {label}", evidence=evidence,
                    action="Проверить предложение и оплату в мессенджере; причинный эффект не установлен. Бюджет не менять.",
                    confidence="medium"))
            elif conversions >= 3 and payment_truth and payments.get("evidence_available") is True:
                recs.append(recommendation(priority="white", kind="direct_cost_review",
                    title=f"Сверить расходы прямого входа: {label}", evidence=evidence,
                    action="Проверить подтверждённый расход и источник конверсий, не считать когорту победителем или причиной роста. Бюджет не менять.",
                    confidence="medium"))
    raw_complete = funnel.get("evidence_available") is not False
    start_to_demo = pct(demo_sent, start_users)
    # Independent volumes are useful for triage, never proof that the same
    # people dropped out or that an offer, creative or payment provider failed.
    raw_notice = "Счётчики относятся к разным группам пользователей; переход и причина потери не доказаны."
    raw_confidence = "medium" if confidence == "high" else confidence
    if raw_complete and start_users >= 20 and start_to_demo is not None and start_to_demo < 35:
        recs.append(recommendation(
            priority="yellow",
            kind="start_to_demo_drop",
            title="Проверить соотношение входов и демо",
            evidence=[f"/start: {start_users}", f"demo_sent: {demo_sent}", f"Отношение объёмов: {start_to_demo}%", raw_notice],
            action="Проверить первый экран и кнопку демо; общие события не доказывают проблему конкретного креатива.",
            confidence=raw_confidence,
        ))

    if raw_complete and demo_ack >= 10 and paid == 0 and payment_truth:
        recs.append(recommendation(
            priority="yellow",
            kind="creative_offer_mismatch",
            title="Сверить подтверждения демо и оплаты",
            evidence=[f"demo_ack: {demo_ack}", f"paid_users: {paid}", raw_notice],
            action="Не увеличивать бюджет. Проверить post-demo оффер и когорты до изменения креативов.",
            confidence=raw_confidence,
            risk="medium",
        ))

    # Separate offer friction from actual payment friction. A tariff view is not
    # a checkout attempt; payment_started is emitted only after a real provider
    # invoice/confirmation surface has been created.
    if raw_complete and tariff_open >= 5 and checkout_started == 0:
        recs.append(recommendation(
            priority="yellow",
            kind="tariff_to_checkout_drop",
            title="Сверить просмотры тарифов и checkout",
            evidence=[
                f"tariff_open: {tariff_open}",
                f"checkout_started: {checkout_started}",
                f"Отношение объёмов: {pct(checkout_started, tariff_open) or 0}%", raw_notice,
            ],
            action="Проверить упаковку тарифов, ценность пакетов, доверие и CTA до платёжного экрана. Платёжный провайдер пока не считать виноватым.",
            confidence=raw_confidence,
            risk="medium",
        ))

    if raw_complete and checkout_started >= 3 and paid == 0 and payment_truth:
        recs.append(recommendation(
            priority="yellow",
            kind="checkout_to_payment_drop",
            title="Сверить начатые checkout и подтверждённые оплаты",
            evidence=[
                f"checkout_started: {checkout_started}",
                f"paid_users: {paid}",
                f"Отношение объёмов: {pct(paid, checkout_started) or 0}%", raw_notice,
            ],
            action="Проверить конкретный платёжный UX: Stars/top-up возврат, YooKassa redirect, ошибки pre-checkout и доверие на финальном подтверждении. Не менять рекламу до проверки checkout.",
            confidence=raw_confidence,
            risk="medium",
        ))

    # Aggregate checkout activity is not a measured acquisition cohort.
    # Only mature, same-receipt campaigns may support campaign-specific advice.
    verified = dict(snapshot.get("verified_acquisition") or {})
    if verified.get("complete") and not access_count:
        for cohort in list(verified.get("items") or [])[:5]:
            choices = safe_int(cohort.get("mature_choices"))
            starts = safe_int(cohort.get("mature_starts"))
            conversions = safe_int(cohort.get("mature_paid"))
            if choices < 20 or not 0 <= conversions <= starts <= choices:
                continue
            label = f"{cohort['campaign']} / {cohort['creative']} / {cohort['platform']} (ссылка #{cohort.get('registered_link_id', 'unknown')})"
            evidence = [f"Подтверждённая когорта первых 24 ч: {choices}",
                        f"Входы: {starts}; оплаты: {conversions}"]
            if starts * 100 < choices * 35:
                recs.append(recommendation(priority="yellow", kind="verified_entry_drop",
                    title=f"Проверить переход: {label}", evidence=evidence,
                    action="Проверить кнопку входа, запуск мессенджера и обещание креатива. Бюджет не менять.",
                    confidence="medium"))
            elif starts >= 10 and conversions >= 3 and payment_truth and payments.get("evidence_available") is True:
                recs.append(recommendation(priority="yellow", kind="verified_cost_review",
                    title=f"Сверить расходы: {label}", evidence=evidence,
                    action="Сверить фактический расход кабинета и CAC этой когорты; не увеличивать бюджет по одним конверсиям.",
                    confidence="medium", risk="medium"))
    if (payments.get("evidence_available") is True and safe_int(payments.get("rub_paid_users")) >= 3
            and revenue_minor > 0 and access_count == 0 and payment_truth):
        recs.append(recommendation(priority="white", kind="observed_payments",
            title="Есть оплаты, источник расходов требует проверки",
            evidence=[f"paid_users: {paid}", f"revenue: {money_rub_from_minor(revenue_minor)}"],
            action="Общие оплаты не доказывают эффективность конкретной кампании. Сверить подтверждённые переходы и расходы.",
            confidence=confidence))

    if not recs:
        recs.append(recommendation(
            priority="white",
            kind="observe_more",
            title="Данных пока мало — работаем в режиме наблюдения",
            evidence=["Общие счётчики неполны; отсутствие событий не подтверждено."] if not raw_complete else [f"/start: {start_users}", f"demo_ack: {demo_ack}", f"paid_users: {paid}"],
            action="Продолжать сбор событий, закрыть разметку расходов и не включать автоуправление бюджетом.",
            confidence=confidence,
        ))

    recs.append(recommendation(
        priority="white",
        kind="autopilot_safety_contract",
        title="Автопилот v0 ничего не применяет сам",
        evidence=["external_writes_enabled=False", "budget_writes_enabled=False", "conversion_postbacks_enabled=False"],
        action="Следующий этап — Action Inbox с подтверждением, затем guarded apply с лимитами.",
        confidence="high",
    ))
    return recs


def studio_experiment_group(entry: dict[str, Any]) -> tuple[str, ...]:
    link = entry["link"]
    return entry["lane"], link["source"], link["placement"], link["destination"], entry["platform"]


def studio_experiment_recommendations(entries: list[dict[str, Any]], *, experiment_id: str,
                                      period: str, horizon_hours: int, owner_id: int) -> list[dict[str, Any]]:
    """Read-only evidence triage; absent exact provider cost can never authorize optimization."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for entry in entries:
        groups.setdefault(studio_experiment_group(entry), []).append(entry)
    results = []
    for segment, group in sorted(groups.items()):
        variants = {entry["link"]["variant_id"] for entry in group if entry["starts"] >= 20}
        incomplete_net = any(not row["net_complete"] for entry in group for row in entry["money"].values())
        immature = any(entry["pending"] or entry["starts"] < 20 for entry in group) or len(variants) < 2
        fingerprint = hashlib.sha256(json.dumps({"experiment": experiment_id, "period": period,
            "horizon": horizon_hours, "owner": owner_id, "segment": segment, "entries": group},
            ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if incomplete_net:
            kind, title = "studio_refund_review", "Сверить неподтверждённые возвраты"
            action = "Дождаться подтверждённого возврата в существующем платёжном контуре. Оптимизация заблокирована."
        elif immature:
            kind, title = "studio_observe_more", "Дождаться зрелых сопоставимых наблюдений"
            action = "Наблюдать без изменения рекламы. Нужно не менее 20 зрелых входов каждого из минимум двух точных вариантов и отсутствие незрелых входов."
        else:
            kind, title = "studio_cost_verification_required", "Сверить точные расходы эксперимента"
            action = "Подтвердить расходы по этому точному сегменту, включая применимые комиссии. До этого оптимизация заблокирована; не выбирать победителя и не менять бюджет."
        results.append(recommendation(priority="yellow" if incomplete_net else "white", kind=kind,
            title=title + " · " + " / ".join(segment), evidence=[f"Эксперимент: {experiment_id}; период {period}; окно {horizon_hours} ч",
                "Точный сегмент: " + " / ".join(segment),
                f"Зрелых вариантов ≥20 входов: {len(variants)}; незрелых входов/выборов: {sum(item['pending'] for item in group)}",
                "Вариант / ссылка / зрелые входы / оплаченные: " + "; ".join(
                    f"{item['link']['variant_id']} / #{item['link']['registered_link_id']} / {item['starts']} / {item['paid']}" for item in group),
                "Точный расход неизвестен; CAC/ROAS/прибыль и причинный эффект не подтверждены.",
                "Снимок доказательств: " + fingerprint], action=action, confidence="medium" if not immature and not incomplete_net else "low"))
    return results


def _slug(value: Any, fallback: str) -> str:
    raw = str(value or "").strip().lower()
    safe = re.sub(r"[^a-z0-9_:-]+", "_", raw).strip("_")
    return safe[:48] or fallback


def build_growth_action_cards(recommendations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build read-only action inbox cards from Growth Autopilot recommendations.

    Cards are navigation/evidence objects only. They intentionally carry the same
    manual-review safety contract as source recommendations and cannot be applied
    automatically.
    """

    cards: list[dict[str, Any]] = []
    for idx, rec in enumerate(recommendations or [], 1):
        kind = _slug(rec.get("kind"), f"action_{idx}")
        priority = str(rec.get("priority") or "white")
        card = {
            "id": f"ga:{idx}:{kind}",
            "idx": idx,
            "kind": kind,
            "priority": priority,
            "title": str(rec.get("title") or "Growth action"),
            "evidence": [str(x) for x in list(rec.get("evidence") or [])[:6]],
            "recommended_action": str(rec.get("recommended_action") or "Открыть рекомендацию и проверить вручную."),
            "confidence": str(rec.get("confidence") or "low"),
            "risk": str(rec.get("risk") or "low"),
            "apply_mode": "manual_review_required",
            "autopilot_can_apply_now": False,
        }
        # A read-only button must not silently open a different recommendation
        # when new evidence reorders the list between opening and clicking.
        identity = {k: v for k, v in card.items() if k not in {"id", "idx"}}
        card["view_id"] = "ga:h" + hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()[:16]
        cards.append(card)
    return cards


def find_growth_action_card(cards: list[dict[str, Any]], card_id: str | None) -> dict[str, Any] | None:
    wanted = str(card_id or "")
    wanted_idx = None
    match = re.match(r"^ga:(\d+)$", wanted)
    if match:
        wanted_idx = safe_int(match.group(1))
    for card in cards or []:
        if str(card.get("id")) == wanted or str(card.get("view_id")) == wanted:
            return card
        if wanted_idx is not None and safe_int(card.get("idx")) == wanted_idx:
            return card
    return None


def format_growth_action_inbox(cards: list[dict[str, Any]], *, period: str) -> str:
    lines = [
        "📥 Growth Action Inbox",
        "read-only: карточки действий → доказательства → ручная проверка",
        "",
        f"Период: {period}",
        f"Карточек: {len(cards)}",
        "",
    ]
    if not cards:
        lines.append("Пока нет действий. Автопилот ничего не применяет сам.")
        return "\n".join(lines).strip()
    for card in cards[:10]:
        lines.extend([
            f"{safe_int(card.get('idx'))}. {priority_icon(str(card.get('priority')))} {card.get('title')}",
            f"   Тип: {card.get('kind')} | уверенность: {card.get('confidence')} | риск: {card.get('risk')}",
            f"   Режим: {card.get('apply_mode')}",
            "",
        ])
    lines.extend([
        "🛡 Safety lock",
        "— карточки не меняют бюджеты;",
        "— не отправляют postbacks;",
        "— не меняют тарифы/воронку;",
        "— любые действия только вручную после проверки.",
    ])
    return "\n".join(lines).strip()


def format_growth_action_card(card: dict[str, Any] | None, *, period: str) -> str:
    if not card:
        return "📥 Growth Action Inbox\n\nКарточка не найдена. Вернитесь к списку действий."
    lines = [
        "📥 Growth Action",
        "",
        f"Период: {period}",
        f"Приоритет: {priority_icon(str(card.get('priority')))} {card.get('priority')}",
        f"Тип: {card.get('kind')}",
        f"Название: {card.get('title')}",
        f"Уверенность: {card.get('confidence')}",
        f"Риск: {card.get('risk')}",
        "",
        "Что сделать вручную:",
        str(card.get("recommended_action") or "Проверить вручную."),
        "",
        "Доказательства:",
    ]
    evidence = list(card.get("evidence") or [])
    if evidence:
        for item in evidence[:8]:
            lines.append(f"— {item}")
    else:
        lines.append("— доказательств пока нет")
    lines.extend([
        "",
        "Safety:",
        f"— apply_mode={card.get('apply_mode')}",
        f"— autopilot_can_apply_now={card.get('autopilot_can_apply_now')}",
    ])
    return "\n".join(lines).strip()


def fmt_pct(value: Any) -> str:
    return "—" if value is None else f"{float(value):.1f}%"


def priority_icon(priority: str) -> str:
    return {
        "red": "🔴",
        "yellow": "🟡",
        "green": "🟢",
        "white": "⚪",
    }.get(str(priority), "⚪")


def format_growth_autopilot_report(snapshot: dict[str, Any]) -> str:
    funnel = dict(snapshot.get("funnel") or {})
    payments = dict(snapshot.get("payments") or {})
    ad_links = dict(snapshot.get("ad_links") or {})
    dq = dict(snapshot.get("data_quality") or {})
    recs = list(snapshot.get("recommendations") or [])

    paid_users = _paid_users_from_snapshot(funnel=funnel, payments=payments)
    payment_rows = safe_int(payments.get("payments"))
    def shown(value: Any) -> str:
        return "недоступно" if value is None else str(safe_int(value))
    def ratio(part: str, whole: str) -> str:
        return fmt_pct(None if funnel.get(part) is None or funnel.get(whole) is None else pct(funnel[part], funnel[whole]))

    lines = [
        "🤖 Growth Autopilot v0",
        "read-only: анализ → рекомендации → доказательства",
        "",
        f"Период: {snapshot.get('period')}",
        *([f"Начало периода (UTC): {snapshot.get('period_start_utc') or 'вся история'}",
           "Единая граница периода; текущие состояния прочитаны отдельно, не атомарный снимок."]
          if snapshot.get("period_read_basis") == "independent_current_state_reads" else []),
        f"Режим: {snapshot.get('autopilot_mode')}",
        "Режим рекомендаций: "+str((snapshot.get("recommendation_policy") or {}).get("mode","RECOMMEND"))+". /adfunding autopilot-mode",
        f"Достоверность данных: {dq.get('confidence', 'low')}",
        "",
        "📊 Общие события за период (отношения объёмов, не когортная конверсия)",
        f"— рекламные клики: {shown(funnel.get('ad_clicks'))}",
        f"— /start: {shown(funnel.get('start_users'))}; общие входы не относятся к одной рекламной когорте",
        f"— демо отправлено: {shown(funnel.get('demo_sent_users'))} ({fmt_pct(funnel.get('start_to_demo_pct'))} от /start)",
        f"— демо подтверждено: {shown(funnel.get('demo_ack_users'))} ({fmt_pct(funnel.get('demo_to_ack_pct'))} от demo)",
        f"— тарифы открыли: {shown(funnel.get('tariff_open_users'))} ({fmt_pct(funnel.get('ack_to_tariff_pct'))} от ack)",
        f"— checkout начали: {shown(funnel.get('payment_started_users'))} ({ratio('payment_started_users','tariff_open_users')} от тарифов)",
        (f"— оплатили пользователей: {paid_users} ({ratio('paid_users','payment_started_users')} от checkout; {fmt_pct(funnel.get('start_to_paid_pct'))} от /start)"
         if payments.get("evidence_available") is not False else "— оплатили пользователей: данные недоступны; конверсии оплаты неизвестны"),
        "",
        "💰 Деньги / реклама",
        f"— успешных платежей: {payment_rows}" if payments.get("evidence_available") is not False else "— успешных платежей: данные недоступны",
        (f"— подтверждённые рублёвые оплаты без незавершённых возвратов: {money_rub_from_minor(safe_int(payments.get('revenue_minor')))}"
         if payments.get("evidence_available") is True else "— подтверждённая сумма: данные недоступны"),
        f"— Telegram Stars отдельно: {safe_int(payments.get('stars_units'))} XTR" if payments.get("evidence_available") is True else "— Telegram Stars: данные недоступны",
        f"— требуют финансовой сверки: {safe_int(payments.get('unverified_count')) + safe_int(payments.get('refund_review_count'))}" if payments.get("evidence_available") is True else "— состояние финансовой сверки: неизвестно",
        *(["— реестр рекламных ссылок: недоступен; ручные расходы неизвестны"] if ad_links.get("evidence_available") is False else [
            f"— рекламных ссылок в выборке: {safe_int(ad_links.get('links'))}" + ("+ (частичная выборка)" if ad_links.get("complete") is False else ""),
            f"— ссылок без расхода в выборке: {safe_int(ad_links.get('without_spend'))}",
            f"— расход из ссылок (низкая достоверность, только выборка): {money_rub_from_minor(safe_int(ad_links.get('spend_minor_low_confidence')))}",
        ]),
        "",
    ]

    if isinstance(snapshot.get("budget_readiness"), dict):
        lines.extend(format_budget_admission_context(snapshot["budget_readiness"]))
        lines.append("")
    funding = snapshot.get("owner_funding")
    if isinstance(funding, dict):
        lines.append("Рекламный баланс Директа (отдельно от лимита):")
        if funding.get("state") == "HISTORICAL_OBSERVATION":
            amount = funding["amount_minor"]
            whole, fraction = divmod(abs(amount), 100)
            lines.append(f"Последнее подтверждённое наблюдение: {'-' if amount < 0 else ''}{whole}.{fraction:02d} {funding['currency']} ({funding['observed_at']}). Не текущие средства.")
        else:
            lines.append("Актуальная связь с кабинетом или баланс не подтверждены.")
        if funding.get("warning"):
            lines.append("Последний открытый сценарный эпизод: " + funding["warning"]["as_of"] + ". Сумма не является счётом; /adfunding forecast для свежей сверки.")
        lines.append("Автопополнение не разрешено.")
        lines.append("")

    from services.admin_commercial_economics_view import format_commercial_economics

    economics = payments.get("commercial_economics")
    if isinstance(economics, dict):
        lines.extend(format_commercial_economics(economics))
        lines.append("")

    gaps = list(dq.get("gaps") or [])
    if gaps:
        lines.append("🧩 Дыры в данных")
        for gap in gaps[:6]:
            lines.append(f"— {gap}")
        lines.append("")

    lines.append("📌 План действий")
    for idx, rec in enumerate(recs[:8], 1):
        evidence = list(rec.get("evidence") or [])
        lines.extend([
            f"{idx}. {priority_icon(str(rec.get('priority')))} {rec.get('title')}",
            f"   Что сделать: {rec.get('recommended_action')}",
            f"   Уверенность: {rec.get('confidence')} | риск: {rec.get('risk')}",
        ])
        if evidence:
            lines.append("   Доказательства: " + "; ".join(str(x) for x in evidence[:4]))
        lines.append("")

    lines.extend([
        "🛡 Защита от регрессий",
        "— модуль только читает БД;",
        "— бюджеты и рекламные кабинеты не меняет;",
        "— конверсии наружу не отправляет;",
        "— пользовательские сценарии демо/оплат/тарифов не затрагивает.",
    ])
    return "\n".join(lines).strip()

def direct_depletion_forecast(*, balance_minor: int, daily_spend_minor: dict[date, int | None],
                              weekly_commitments_minor: int | None, until: date) -> dict[str, Any]:
    """Scenario only: nominal balance / conservative VAT-inclusive rate.

    All 30 completed calendar days must be present. The provider may revise
    activity; a current campaign limit is a planning bound, not an actual cost.
    """
    result: dict[str, Any] = {"state": "INSUFFICIENT_EVIDENCE", "periods": [], "daily_rate_minor": None,
        "depletion_hours": None, "recommended_topup_minor": None, "weekly_commitments_minor": weekly_commitments_minor}
    if type(until) is not date or type(balance_minor) is not int or not -(2**63-1) <= balance_minor < 2**63:
        return result
    for count in (1, 7, 30):
        since = until - timedelta(days=count-1)
        amounts = [daily_spend_minor.get(since+timedelta(days=index)) for index in range(count)]
        complete = all(type(n) is int and 0 <= n < 2**63 for n in amounts)
        total = sum(n for n in amounts if type(n) is int) if complete else None
        if total is not None and total >= 2**63:
            total = None
        result["periods"].append({"days": count, "since": since.isoformat(), "until": until.isoformat(),
                                  "spend_minor": total, "average_daily_minor": ((total+count-1)//count if total is not None else None)})
    if any(row["spend_minor"] is None for row in result["periods"]):
        return result
    if type(weekly_commitments_minor) is not int or not 0 <= weekly_commitments_minor < 2**63:
        result["state"] = "CURRENT_COMMITMENTS_UNKNOWN"
        return result
    if not weekly_commitments_minor:
        result["state"] = "NO_ACTIVE_COMMITMENTS"
        return result
    rate = max(row["average_daily_minor"] for row in result["periods"])
    if rate == 0:
        result["state"] = "NO_OBSERVED_SPEND"
        return result
    rate = max(rate, (weekly_commitments_minor+6)//7)
    recommendation = max(0, rate*7-balance_minor)
    if recommendation >= 2**63:
        result["state"] = "ESTIMATE_OUT_OF_RANGE"
        return result
    result.update(state="SCENARIO", daily_rate_minor=rate, depletion_hours=max(0, balance_minor)*24//rate,
                  recommended_topup_minor=recommendation)
    return result
