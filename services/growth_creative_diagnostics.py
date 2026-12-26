from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from services.acquisition_attribution import registered_acquisition_dimensions
from services.commercial_funnel_contract import GROUP_BY_DIMENSIONS
from services.growth_autopilot_core import fmt_pct, money_rub_from_minor, parse_ad_spend_to_minor, pct, safe_int

_ATTR_KEYS = ("source", "campaign", "creative")
_EVENT_FIELDS = {
    "ad_click_redirect": "clicks",
    "messenger_choice": "messenger_choices",
    "funnel_start_command": "starts",
    "demo_sent": "demo_sent",
    "demo_ack": "demo_ack",
    "sub_menu_open": "tariff_open",
    "funnel_tariffs_command": "tariff_open",
    "payment_success": "payments",
    "gift_paid": "payments",
}


def _clean(value: Any, *, fallback: str = "unknown", limit: int = 80) -> str:
    text = str(value or "").strip().lower()
    text = " ".join(text.replace("\n", " ").replace("\r", " ").split())
    return (text or fallback)[:limit]


def _meta_from_row(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("meta") or row.get("payload") or ""
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw or "").strip()
    if not text or not text.startswith("{"):
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _creative_key(source: Any, campaign: Any, creative: Any) -> str:
    return "|".join([
        _clean(source),
        _clean(campaign),
        _clean(creative),
    ])


def _empty_bucket(*, source: Any, campaign: Any, creative: Any) -> dict[str, Any]:
    return {
        "source": _clean(source),
        "campaign": _clean(campaign),
        "creative": _clean(creative),
        "links": 0,
        "spend_minor_low_confidence": 0,
        "clicks": 0,
        "messenger_choices": 0,
        "messenger_breakdown": {},
        "starts": 0,
        "demo_sent": 0,
        "demo_ack": 0,
        "tariff_open": 0,
        "payments": 0,
    }


def build_creative_diagnostics(*, ad_links: dict[str, Any], event_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build read-only source/campaign/creative diagnostics from existing evidence.

    The function is pure: no DB access, no external calls, no mutations.
    """

    buckets: dict[str, dict[str, Any]] = {}
    unattributed_events = 0

    for link in list(ad_links.get("latest") or []):
        key = _creative_key(link.get("source"), link.get("campaign"), link.get("creative"))
        bucket = buckets.setdefault(
            key,
            _empty_bucket(source=link.get("source"), campaign=link.get("campaign"), creative=link.get("creative")),
        )
        bucket["links"] += 1
        parsed_spend = link.get("parsed_spend_minor")
        if parsed_spend is None:
            parsed_spend = parse_ad_spend_to_minor(link.get("ad_spend"))
        bucket["spend_minor_low_confidence"] += safe_int(parsed_spend)

    for row in event_rows or []:
        event_name = str(row.get("name") or "")
        field = _EVENT_FIELDS.get(event_name)
        if not field:
            continue
        meta = _meta_from_row(row)
        source = meta.get("source") or meta.get("utm_source")
        campaign = meta.get("campaign") or meta.get("utm_campaign")
        creative = meta.get("creative") or meta.get("utm_creative") or meta.get("utm_content")
        if not any([source, campaign, creative]):
            unattributed_events += 1
            continue
        key = _creative_key(source, campaign, creative)
        bucket = buckets.setdefault(key, _empty_bucket(source=source, campaign=campaign, creative=creative))
        bucket[field] += 1
        if event_name == "messenger_choice":
            messenger = _clean(meta.get("messenger"), fallback="unknown", limit=20)
            breakdown = bucket["messenger_breakdown"]
            breakdown[messenger] = safe_int(breakdown.get(messenger)) + 1

    items = []
    for bucket in buckets.values():
        clicks = safe_int(bucket.get("clicks"))
        starts = safe_int(bucket.get("starts"))
        demo_ack = safe_int(bucket.get("demo_ack"))
        payments = safe_int(bucket.get("payments"))
        spend_minor = safe_int(bucket.get("spend_minor_low_confidence"))
        enriched = dict(bucket)
        enriched["click_to_start_pct"] = pct(starts, clicks)
        enriched["start_to_demo_ack_pct"] = pct(demo_ack, starts)
        enriched["demo_ack_to_payment_pct"] = pct(payments, demo_ack)
        enriched["click_to_payment_pct"] = pct(payments, clicks)
        enriched["cost_per_click_minor_low_confidence"] = int(round(spend_minor / clicks)) if clicks > 0 and spend_minor > 0 else 0
        enriched["cost_per_payment_minor_low_confidence"] = int(round(spend_minor / payments)) if payments > 0 and spend_minor > 0 else 0
        items.append(enriched)

    items.sort(key=lambda x: (safe_int(x.get("payments")), safe_int(x.get("demo_ack")), safe_int(x.get("clicks"))), reverse=True)
    return {
        "items": items,
        "unattributed_events": unattributed_events,
        "tracked_creatives": len(items),
    }


def format_creative_diagnostics(summary: dict[str, Any], *, limit: int = 5) -> list[str]:
    items = list(summary.get("items") or [])
    lines = [
        "🎨 Креативы / кампании (выборка сырых событий, не когортная конверсия и не подтверждённые покупки)",
        f"— отслеживаемых связок: {safe_int(summary.get('tracked_creatives'))}",
        f"— событий без source/campaign/creative: {safe_int(summary.get('unattributed_events'))}",
    ]
    if not items:
        lines.append("— данных по креативам пока нет")
        return lines
    for idx, item in enumerate(items[:limit], 1):
        title = f"{item.get('source')} / {item.get('campaign')} / {item.get('creative')}"
        breakdown = dict(item.get("messenger_breakdown") or {})
        choice_text = (
            f"выбор мессенджера {safe_int(item.get('messenger_choices'))} "
            f"(TG {safe_int(breakdown.get('telegram'))} / VK {safe_int(breakdown.get('vk'))} / MAX {safe_int(breakdown.get('max'))}), "
        )
        lines.append(
            f"{idx}. {title}: клики {safe_int(item.get('clicks'))}, {choice_text}"
            f"/start {safe_int(item.get('starts'))}, "
            f"demo_ack {safe_int(item.get('demo_ack'))}, события оплаты {safe_int(item.get('payments'))}"
        )
        if safe_int(item.get("spend_minor_low_confidence")):
            lines.append(
                f"   Ручная оценка расхода: {money_rub_from_minor(item.get('spend_minor_low_confidence'))}. "
                "CPC/CPP нельзя вычислить из общих счётчиков и ручной разметки."
            )
    return lines

def build_verified_acquisition_cohorts(rows: list[dict[str, Any]], *, complete: bool, now: datetime,
                                       link: dict[str, Any] | None = None, horizon_hours: int | None = None) -> dict[str, Any]:
    """Reduce only one-shot consent receipts, never merge unrelated users or campaigns.

    The receipt is deliberately removed at this boundary; admin reports receive
    aggregate counters and campaign labels, not journey/user identifiers.
    """
    if horizon_hours is not None and horizon_hours not in (24, 168):
        raise ValueError("Некорректное окно наблюдения.")
    horizon = timedelta(hours=horizon_hours or 24)

    def utc(raw: Any) -> datetime:
        # Receipt and event owners record UTC. A missing, non-UTC or
        # noncanonical time must not silently become an early conversion.
        value = datetime.fromisoformat(str(raw or ""))
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("missing canonical UTC evidence")
        return value

    fields = ("choices", "starts", "demo_ack", "tariff_open", "paid", "paid_yookassa", "paid_stars", "withdrawn")
    buckets: dict[tuple[str, ...], dict[str, Any]] = {}
    seen: set[str] = set()
    bridge_pending_choices = 0
    pending_maturity = 0
    for row in rows:
        meta = _meta_from_row(row)
        if row.get("registration_invalid"):
            complete = False
            continue
        if link is not None and any(meta.get(key) != link[key] for key in ("payload", "source", "campaign", "creative")):
            complete = False
            continue
        receipt = str(row.get("correlation_id") or "")
        if meta.get("measurement_scope") != "first_party_link_v2" or not re.fullmatch(r"growth-measurement:[a-f0-9]{64}", receipt):
            complete = False
            continue
        if receipt in seen:
            complete = False
            continue
        seen.add(receipt)
        platform = str(meta.get("messenger") or "")
        if platform not in {"telegram", "vk", "max"}:
            complete = False
            continue
        if meta.get("destination_messenger") not in (None, "", "unknown", platform):
            complete = False
            continue
        dimensions = registered_acquisition_dimensions(meta, actual_messenger=platform)
        # Keep whole-funnel denominators in an unknown-plan cohort. A payment's
        # plan cannot retroactively classify everyone who did not pay.
        # A registered link ID is not a campaign/creative label. For legacy
        # detached reducer input without registration preserve unknown rather
        # than inventing an ID; the DB reader above rejects it for optimization.
        registered_link_id = str(meta.get("registered_link_id") or "unknown")
        key = (registered_link_id,) + tuple(_clean(meta.get(k)) for k in _ATTR_KEYS) + (platform,) + tuple(dimensions[k] for k in GROUP_BY_DIMENSIONS)
        bucket = buckets.setdefault(key, {**dict(zip(("registered_link_id", *_ATTR_KEYS, "platform", *GROUP_BY_DIMENSIONS), key, strict=True)),
                                         **dict.fromkeys(fields, 0), **{"mature_"+f:0 for f in fields}})
        try:
            created = datetime.fromisoformat(str(row.get("created_at") or ""))
            if horizon_hours is not None:
                created = utc(row["created_at"])
            elif created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age = now-created
        except ValueError:
            complete = False
            continue
        if age < timedelta(0):
            complete = False
            continue
        flags = {field: bool(row.get(field)) for field in fields[1:]}
        flags["paid"] = flags["paid_yookassa"] or flags["paid_stars"]
        if safe_int(row.get("starts")) > 1:
            complete = False
            flags = dict.fromkeys(fields[1:], False)
        if not flags["starts"] and any(flags.values()):
            # A user could have erased the entry while an older bridge row
            # was in-flight; incomplete proof cannot justify optimization.
            complete = False
            flags = dict.fromkeys(fields[1:], False)
        flags["choices"] = True
        if row.get("bridge_pending") and flags["starts"] and not flags["withdrawn"]:
            bridge_pending_choices += 1
            complete = False
        fixed = flags
        if horizon_hours is not None:
            fixed = dict(flags)
            if age < horizon:
                pending_maturity += int(not flags["withdrawn"])
            elif not flags["withdrawn"]:
                try:
                    choice_at = created
                    start_at = utc(row.get("start_at")) if flags["starts"] else None
                    if start_at is not None and not choice_at <= start_at <= now:
                        raise ValueError("start outside causal interval")
                    fixed["starts"] = bool(start_at and start_at <= choice_at+horizon)
                    for stage in ("demo_ack", "tariff_open", "paid_yookassa", "paid_stars"):
                        if flags[stage]:
                            stage_at = utc(row.get(stage+"_at"))
                            if start_at is None or not start_at <= stage_at <= now:
                                raise ValueError("stage outside causal interval")
                            fixed[stage] = stage_at <= choice_at+horizon
                    fixed["paid"] = fixed["paid_yookassa"] or fixed["paid_stars"]
                except (ValueError, KeyError, TypeError):
                    complete = False
        for field in fields:
            bucket[field] += int(flags[field])
            # Keep already-observed historical counts, but do not use a
            # withdrawn (or ambiguous) receipt for recommendations.
            if age >= horizon and not flags["withdrawn"]:
                bucket["mature_"+field] += int(fixed[field])
    items = sorted(buckets.values(), key=lambda b: (-b["mature_choices"], -b["choices"], b["campaign"], b["creative"], b["platform"]))
    return {"complete": complete, "items": items, **{field: sum(row[field] for row in items) for field in fields},
            "mature_choices": sum(row["mature_choices"] for row in items),
            "bridge_pending_choices": bridge_pending_choices,
            "horizon_hours": horizon_hours, "pending_maturity": pending_maturity}


def build_cross_platform_attribution(verified_acquisition: dict[str, Any]) -> dict[str, Any]:
    """Aggregate only verified mature receipt cohorts by canonical dimensions.

    No provider impression/spend data is present in this owner. An absent cost
    is None, never 0 or a sum of manually entered link budgets. It cannot
    trigger financial recommendations or compare profitability.
    """
    result: dict[str, Any] = {
        "complete": verified_acquisition.get("complete") is True,
        "group_by": GROUP_BY_DIMENSIONS,
        "items": [],
        "cost_evidence": "unknown_no_verified_exact_slice_cost",
        "profitability_comparison_allowed": False,
    }
    if not result["complete"]:
        return result
    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    fields = ("mature_choices", "mature_starts", "mature_demo_ack", "mature_tariff_open",
              "mature_paid", "mature_paid_yookassa", "mature_paid_stars")
    for row in verified_acquisition.get("items") or []:
        if not all(type(row.get(field)) is int for field in fields):
            result["complete"] = False
            return result
        choices, starts, demo, tariff, paid, rub, stars = (row[field] for field in fields)
        if not (0 <= starts <= choices and 0 <= demo <= starts and 0 <= tariff <= starts and
                0 <= paid <= starts and 0 <= rub <= paid and 0 <= stars <= paid and max(rub, stars) <= paid <= rub+stars):
            result["complete"] = False
            return result
        dimensions = registered_acquisition_dimensions(row, actual_messenger=str(row.get("platform") or ""))
        if row.get("destination_messenger") not in (None, "", "unknown", dimensions["destination_messenger"]):
            result["complete"] = False
            return result
        key = tuple(dimensions[k] for k in GROUP_BY_DIMENSIONS)
        bucket = groups.setdefault(key, {**dimensions, **dict.fromkeys(fields, 0),
                                         "verified_ad_spend_minor": None,
                                         "verified_impressions": None,
                                         "verified_revenue_minor": None,
                                         "cac_minor": None, "cpa_minor": None,
                                         "roas": None, "romi": None, "profit_minor": None})
        for field in fields:
            bucket[field] += row[field]
    for bucket in groups.values():
        choices = bucket["mature_choices"]
        starts = bucket["mature_starts"]
        bucket["observed_entry_rate_pct"] = pct(starts, choices) if choices else None
        bucket["observed_paid_rate_pct"] = pct(bucket["mature_paid"], choices) if choices else None
        bucket["sufficient_observed_sample"] = choices >= 20
    # Stable dimensional ordering, intentionally not a winner ranking.
    result["items"] = [groups[key] for key in sorted(groups)]
    return result


def format_cross_platform_attribution(summary: dict[str, Any], *, limit: int = 5) -> list[str]:
    lines = ["📊 Рекламная система → место показа → конечный мессенджер"]
    if summary.get("complete") is not True:
        return lines + ["Доказательства неполны; сравнение недоступно."]
    for item in (summary.get("items") or [])[:limit]:
        rate = item.get("observed_paid_rate_pct")
        rate_text = fmt_pct(rate) if rate is not None else "нет знаменателя"
        lines.append(
            f"• {item['ad_provider']} → {item['ad_placement']} → {item['destination_messenger']} "
            f"(кампания {item['campaign_id']}, креатив {item['creative_id']}, тариф {item['plan_id']}): "
            f"согласованных зрелых переходов {item['mature_choices']}, входов {item['mature_starts']}, "
            f"оплативших {item['mature_paid']} ({rate_text}).")
    if not summary.get("items"):
        lines.append("Нет зрелых согласованных переходов с такой разметкой.")
    lines.append("unknown — данных нет, а не нулевое значение. Место показа не доказывает фактический показ. "
                 "Нет подтверждённых расходов, показов и выручки по точной комбинации; CAC/ROAS/ROMI/прибыль не рассчитаны. "
                 "Никакая площадка или мессенджер не объявлены выгоднее.")
    return lines


def format_verified_acquisition_cohorts(summary: dict[str, Any], *, limit: int = 5) -> list[str]:
    lines = ["🔎 Подтверждённые переходы с согласием (не все рекламные клики)"]
    if not summary.get("complete"):
        if summary.get("bridge_pending_choices"):
            lines.append("Ещё не обработаны события согласованных переходов. Обновите отчёт после фоновой сверки; промежуточные числа скрыты.")
        lines.append("Доказательства неполны или объём превышает безопасный предел. Не использовать для оптимизации.")
        return lines
    lines.extend([f"Выбрали мессенджер: {safe_int(summary.get('choices'))}; вошли: {safe_int(summary.get('starts'))}; "
                  f"тарифы: {safe_int(summary.get('tariff_open'))}; оплаченные переходы: {safe_int(summary.get('paid'))}.",
                  f"YooKassa (RUB): {safe_int(summary.get('paid_yookassa'))}; Stars (XTR): {safe_int(summary.get('paid_stars'))}; "
                  f"отказы/неоднозначный статус согласия: {safe_int(summary.get('withdrawn'))}."])
    if not summary.get("items"):
        lines.append("Нет подтверждённых переходов с такой разметкой. Отсутствие данных не означает нулевую эффективность.")
        return lines
    for item in summary["items"][:limit]:
        lines.append(f"• {item['campaign']} / {item['creative']} / {item['platform']} (ссылка #{item.get('registered_link_id', 'unknown')}, площадка: {item.get('ad_placement', 'unknown')}): "
                     f"выбор {item['choices']}, вход {item['starts']}, демо {item['demo_ack']}, "
                     f"тарифы {item['tariff_open']}, оплата {item['paid']}; зрелых переходов: {item['mature_choices']}.")
        if summary.get("horizon_hours") is not None:
            lines.append(f"  Первые {summary['horizon_hours']} ч: зрелых выборов {item['mature_choices']}, "
                         f"входов {item['mature_starts']}, демо {item['mature_demo_ack']}, "
                         f"тарифов {item['mature_tariff_open']}, оплативших {item['mature_paid']}.")
    if summary.get("horizon_hours") is not None:
        lines.append(f"Числа выше — накопительные исторические исходы; рекомендации используют равное окно первых {summary['horizon_hours']} ч от выбора. "
                     f"Незрелых переходов: {safe_int(summary.get('pending_maturity'))}.")
    lines.append("Счёт ведётся на один подтверждённый переход; способы оплаты могут пересекаться. Отказы исключены из рекомендаций. Расход и ROMI требуют отдельной сверки в рекламном кабинете.")
    return lines


def _wilson_bounds(successes: int, total: int) -> tuple[float, float]:
    """Descriptive 95% Wilson bounds; no causal claim or budget authority."""
    from math import sqrt

    z = 1.96
    proportion = successes / total
    scale = 1 + z * z / total
    centre = (proportion + z * z / (2 * total)) / scale
    radius = z * sqrt(proportion * (1 - proportion) / total + z * z / (4 * total * total)) / scale
    return centre - radius, centre + radius


def _review_label(value: str) -> str:
    return value.translate(str.maketrans("<>&", "‹›＆"))


def _creative_pair_signal(rows: list[dict[str, Any]], field: str, label: str) -> str:
    # Only an exactly comparable pair; choosing the apparent extremes of many
    # candidates would exaggerate an observational difference.
    if len(rows) != 2 or len({row["creative"] for row in rows}) != 2 or any(row["mature_choices"] < 20 for row in rows):
        return f"{label}: для сравнения нужна пара вариантов с ≥20 зрелыми переходами у каждого."
    a, b = rows
    lo_a, hi_a = _wilson_bounds(a[field], a["mature_choices"])
    lo_b, hi_b = _wilson_bounds(b[field], b["mature_choices"])
    if lo_a > hi_b:
        first, second = a, b
    elif lo_b > hi_a:
        first, second = b, a
    else:
        return f"{label}: наблюдаемые интервалы пересекаются; преимущества не подтверждены."
    return (f"{label}: наблюдаемый разрыв между «{_review_label(first['creative'])}» и «{_review_label(second['creative'])}» "
            "(описательные 95% интервалы не пересекаются). Проверьте различия ссылок, аудиторий и периода показа.")


def format_local_creative_review(summary: dict[str, Any], *, period: str, page: int) -> tuple[str, bool]:
    """Bounded, first-party review, separated by source/campaign/messenger.

    A chosen messenger is a receipt, not a unique person or advertisement
    impression. This does not rank ads, infer revenue, or execute a change.
    """
    if type(page) is not int or not 0 <= page < 2000:
        raise ValueError("Некорректная страница анализа креативов.")
    horizon = summary.get("horizon_hours")
    if horizon not in (None, 24, 168):
        raise ValueError("Некорректное окно наблюдения.")
    window = (f"Равное окно первых {horizon} ч от выбора; незрелых переходов: {safe_int(summary.get('pending_maturity'))}."
              if horizon else "Накопительный анализ: зрелые переходы ≥24 ч без отзыва согласия; время наблюдения неодинаково.")
    header = ("🎯 Анализ креативов · только локальные согласованные переходы\n"
              f"Период выбора (UTC): {period}. {window}\n"
              "Сравнение только внутри одинаковых меток источника, кампании, площадки и мессенджера.")
    payment_scope = ("Оплаты — подтверждённые локальным исполнением в этом окне, не время списания у провайдера и не прибыль. "
                     if horizon else "Оплаты — валовые оплаченные переходы на момент отчёта, не прибыль. ")
    footer = ("Это не случайный A/B-тест и не атрибуция рекламного кабинета. "
              + payment_scope +
              "Нет данных о полной аудитории или расходах; CAC/ROMI не рассчитываются. "
              "Никаких отправок и изменений бюджета.")
    if summary.get("complete") is not True:
        pending = "Ещё не обработаны события согласованных переходов. Обновите анализ после фоновой сверки. " if summary.get("bridge_pending_choices") else ""
        return f"{header}\n\n{pending}Доказательства неполны. Сравнение и рекомендации заблокированы.\n\n{footer}", False
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    fields = ("mature_choices", "mature_starts", "mature_demo_ack", "mature_tariff_open", "mature_paid",
              "mature_paid_yookassa", "mature_paid_stars")
    for row in summary.get("items", []):
        if not all(type(row.get(field)) is int for field in fields):
            return f"{header}\n\nДоказательства неполны. Сравнение заблокировано.\n\n{footer}", False
        choices, starts, demo, tariff, paid, rub, stars = (row[field] for field in fields)
        if not (0 <= starts <= choices and 0 <= demo <= starts and 0 <= tariff <= starts and 0 <= paid <= starts and 0 <= rub <= paid and 0 <= stars <= paid
                and max(rub, stars) <= paid <= rub+stars):
            return f"{header}\n\nДоказательства непротиворечивой воронки отсутствуют. Сравнение заблокировано.\n\n{footer}", False
        if not choices or any(not isinstance(row.get(key), str) or row[key] in ("", "unknown") for key in (*_ATTR_KEYS, "platform")):
            continue
        key = (row["source"], row["campaign"], row["platform"],
               str(row.get("ad_provider") or "unknown"), str(row.get("ad_placement") or "unknown"),
               str(row.get("campaign_id") or "unknown"))
        groups.setdefault(key, []).append(row)
    pages = []
    for key, rows in sorted(groups.items()):
        ordered = sorted(rows, key=lambda row: (row["creative"], row.get("registered_link_id", "unknown")))
        for offset in range(0, len(ordered), 4):
            pages.append((key, ordered, offset))
    if not pages:
        return f"{header}\n\nНет зрелых переходов с полной разметкой. Это не доказательство нулевой эффективности.\n\n{footer}", False
    if page >= len(pages):
        raise ValueError("Страница изменилась. Откройте анализ заново.")
    (source, campaign, platform, provider, placement, campaign_id), group, offset = pages[page]
    def dimension_label(value: str) -> str:
        return "неизвестно" if value == "unknown" else _review_label(value)
    lines = [header, f"\n{_review_label(source)} / {_review_label(campaign)} / {_review_label(platform)} · страница {page+1}/{len(pages)}\n"
                     f"Рекламная система: {dimension_label(provider)}; площадка: {dimension_label(placement)}; ID кампании: {dimension_label(campaign_id)}"]
    for row in group[offset:offset+4]:
        choices, starts, demo, tariff, paid, rub, stars = (row[field] for field in fields)
        def rates(count: int, total: int) -> str:
            return fmt_pct(pct(count, total)) if total else "нет знаменателя"
        lines.extend((
            f"\n• {_review_label(row['creative'])} · ссылка #{dimension_label(row.get('registered_link_id', 'unknown'))} · выбор {choices}; вход {starts} ({rates(starts, choices)})",
            f"Демо {demo} ({rates(demo, starts)} от входа); тарифы {tariff} ({rates(tariff, starts)} от входа); "
            f"оплатили {paid} ({rates(paid, choices)} от выбора).",
            f"YooKassa {rub} (RUB); Stars {stars} (XTR), способы могут пересекаться.",
        ))
        if choices < 20:
            lines.append("Мало наблюдений: не сравнивать эффективность.")
        elif starts * 100 < choices * 35:
            lines.append("Проверить переход /start, ссылку и кнопку этого мессенджера до работы с креативом.")
        elif starts >= 10 and demo == 0:
            lines.append("Проверить доставку демо и действие «Прослушал» в этом мессенджере.")
        elif starts >= 10 and tariff == 0:
            lines.append("Проверить доступность тарифа, актуальность цены и переход к покупке.")
        else:
            lines.append("Сверить текст и обещание креатива с реальным маршрутом; проверить вручную.")
    if horizon is not None and len({row["creative"] for row in group}) == len(group):
        from services.metrotherapy_creative_experiments import MarketingVariantPerformance, evaluate_marketing_experiment

        entry = evaluate_marketing_experiment(tuple(
            MarketingVariantPerformance(variant_id=row["creative"], messenger_choices=row["mature_choices"],
                                        messenger_starts=row["mature_starts"])
            for row in group), objective="messenger_start_rate", minimum_impressions=20)
        if entry.leader and len(entry.ranking) >= 2:
            lines.append(f"Наблюдаемый лидер вход/выбор: {_review_label(entry.leader)}. Не победитель эксперимента.")
    lines.extend(("\n" + _creative_pair_signal(group, "mature_starts", "Вход/выбор"),
                  _creative_pair_signal(group, "mature_paid", "Оплата/выбор"), "\n" + footer))
    return "\n".join(lines), page+1 < len(pages)


def direct_review_items(summary: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The same read-only validity contract for direct CSV and descriptive review."""
    if summary.get("complete") is not True or summary.get("horizon_hours") not in (24, 168):
        return None
    rows = summary.get("items")
    if (not isinstance(rows, list) or len(rows) > 2000
            or type(summary.get("mature_starts")) is not int or type(summary.get("pending_starts")) is not int
            or summary["mature_starts"] < 0 or summary["pending_starts"] < 0):
        return None
    fields = ("mature_starts", "mature_demo_ack", "mature_tariff_open", "mature_paid",
              "mature_paid_yookassa", "mature_paid_stars")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not all(type(row.get(field)) is int for field in fields):
            return None
        starts, demo, tariff, paid, rub, stars = (row[field] for field in fields)
        key = (row.get("registered_link_id"), row.get("platform"))
        if (not isinstance(key[0], str) or not key[0].isdigit() or not isinstance(key[1], str)
                or key[1] not in {"telegram", "vk", "max"}
                or key in seen or not all(isinstance(row.get(k), str) and row[k] for k in ("ad_provider", "campaign", "creative"))
                or not (starts > 0 and 0 <= demo <= starts and 0 <= tariff <= starts and 0 <= paid <= starts
                        and 0 <= rub <= paid and 0 <= stars <= paid and max(rub, stars) <= paid <= rub+stars)):
            return None
        seen.add(key)
    if sum(row["mature_starts"] for row in rows) != summary.get("mature_starts"):
        return None
    return rows


def format_direct_creative_review(summary: dict[str, Any], *, period: str, page: int) -> tuple[str, bool]:
    """Descriptive local direct-start outcomes; no choice, click or winner ranking."""
    if type(page) is not int or not 0 <= page < 2000:
        raise ValueError("Некорректная страница анализа креативов.")
    rows = direct_review_items(summary)
    header = ("🎯 Прямые входы без сайта · локальный анализ креативов\n"
              f"Период старта (UTC): {period}; окно первых {summary.get('horizon_hours', '—')} ч.")
    footer = ("Расход и CAC не подтверждены. Это не сравнение рекламных показов или причинный победитель. "
              "Оплаты — выполненные валовые исходы; RUB и XTR могут пересекаться. "
              "Нет внешнего импорта; бюджет не менять.")
    if rows is None:
        return f"{header}\nДоказательства неполны, анализ отключён.\n\n{footer}", False
    if not rows:
        return f"{header}\nНет зрелых подтверждённых прямых входов.\n\n{footer}", False
    size = 5
    lines = [header, f"Незрелых входов: {summary['pending_starts']}; зрелых: {summary['mature_starts']}."]
    for item in rows[page*size:(page+1)*size]:
        starts = item["mature_starts"]
        lines.append(f"• #{item['registered_link_id']} / {_review_label(item['campaign'])} / {_review_label(item['creative'])} / {item['platform'].upper()}: "
                     f"прямых входов {starts}; демо {item['mature_demo_ack']}; тариф {item['mature_tariff_open']}; "
                     f"оплат {item['mature_paid']} (RUB {item['mature_paid_yookassa']}, XTR {item['mature_paid_stars']}).")
    if page*size >= len(rows):
        lines.append("Нет строк на этой странице.")
    lines.append(footer)
    return "\n".join(lines), (page+1)*size < len(rows)
