"""Presentation of canonical commercial evidence, never a calculator or cost owner."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

_UNKNOWN = "не подтверждено"
_HORIZONS = (7, 14, 30, 60, 90, 180)
_MISSING_LABELS = {
    "verified_ad_spend": "подтверждённые рекламные расходы",
    "provider_fees": "комиссии провайдеров",
    "variable_costs": "переменные затраты",
    "cohort_cost_and_retention": "сопоставимость затрат и удержания когорты",
}
_LTV_STATUS = {
    "not_mature": "когорта ещё не созрела",
    "no_eligible_buyers": "нет подходящих покупателей",
    "missing_evidence": "неполные доказательства",
}


def format_currency_fact(amount: Any, currency: str) -> str:
    if type(amount) is not int:
        return _UNKNOWN
    if currency == "RUB":
        sign = "-" if amount < 0 else ""
        rubles, kopecks = divmod(abs(amount), 100)
        return f"{sign}{rubles}" + (f".{kopecks:02d}" if kopecks else "") + " ₽"
    if currency == "XTR":
        return f"{amount} XTR"
    return _UNKNOWN


def _decimal_fact(raw: Any) -> Decimal | None:
    if type(raw) not in (str, int):
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _format_ltv(raw: Any, currency: str) -> str:
    value = _decimal_fact(raw)
    if value is None:
        return _UNKNOWN
    divisor = 100 if currency == "RUB" else 1
    return f"{value / divisor:.2f} {'₽' if currency == 'RUB' else 'XTR'}"


def format_commercial_economics(report: dict[str, Any] | None, *, show_ltv: bool = True,
                                compact: bool = False) -> list[str]:
    """Fail closed for missing evidence, unsupported currencies and unknown inputs."""
    lines = ["📒 Подтверждённая экономика когорты оплат" if show_ltv else "📒 Подтверждённые денежные факты"]
    if not isinstance(report, dict) or report.get("evidence_available") is not True:
        return lines + ["Недостаточно проверенных данных платёжного реестра. Доход, расходы и LTV: не подтверждены."]
    currencies = report.get("currencies")
    if not isinstance(currencies, dict):
        return lines + ["Данные по валютам недоступны."]
    for currency in ("RUB", "XTR"):
        row = currencies.get(currency)
        if not isinstance(row, dict):
            continue
        def measured(field: str) -> str:
            return format_currency_fact(row.get(field), currency)
        lines.append(f"— {currency}: получено {measured('gross_captured_minor')}; возвраты {measured('confirmed_refund_minor')}; остаток до комиссий {measured('net_receipts_before_fees_minor')}.")
        kinds = row.get("purchase_kinds") or {}
        lines.append(f"  Первые покупки: {kinds.get('first_purchase', _UNKNOWN)}; повторные пакеты: {kinds.get('repeat_package_purchase', _UNKNOWN)}; подарки: {kinds.get('gift_paid', _UNKNOWN)}.")
        if currency == "RUB":
            lines.append(f"  Рекламный расход: {measured('ad_spend_minor')}; комиссии: {measured('provider_fees_minor')}; переменные затраты: {measured('cost_minor')}.")
            lines.append(f"  Вклад после рекламы: {measured('contribution_after_ads_minor')}; прибыль: {measured('profit_minor')}.")
            if not compact:
                ratios = []
                for key, label in (("cac_minor", "CAC"), ("cpa_minor", "CPA"), ("roas", "ROAS"), ("romi", "ROMI")):
                    value = _decimal_fact(row.get(key))
                    shown = _UNKNOWN if value is None else f"{value / 100:.2f} ₽" if key.endswith("_minor") else f"{value:.4f}"
                    ratios.append(f"{label}: {shown}")
                lines.append("  " + "; ".join(ratios) + ".")
        if show_ltv:
            ltv = row.get("ltv_minor") or {}
            evidence = row.get("ltv_evidence") or {}
            parts = []
            for horizon in _HORIZONS:
                key = str(horizon)
                meta = evidence.get(key) or {}
                status = meta.get("status")
                mature = meta.get("mature_buyers")
                pending = meta.get("immature_buyers")
                ambiguous = meta.get("ambiguous_buyers")
                if status == "verified" and type(mature) is int and mature > 0 and _decimal_fact(ltv.get(key)) is not None:
                    result = _format_ltv(ltv[key], currency) + f", зрелых {mature}"
                else:
                    result = _LTV_STATUS.get(str(status), _UNKNOWN)
                    if type(mature) is int:
                        result += f", зрелых {mature}"
                if type(pending) is int and pending:
                    result += f", незрелых {pending}"
                if type(ambiguous) is int and ambiguous:
                    result += f", неоднозначных {ambiguous}"
                parts.append(f"{horizon} д: {result}")
            lines.append("  LTV (чистые поступления до комиссий на зрелого покупателя): " + "; ".join(parts) + ".")
    if show_ltv and isinstance(report.get("ltv_as_of_utc"), str):
        try:
            as_of = datetime.fromisoformat(report["ltv_as_of_utc"])
        except ValueError:
            as_of = None
        if as_of is not None and as_of.utcoffset() == timedelta(0):
            lines.append(f"Срез зрелости LTV (UTC): {as_of.isoformat()}.")
    missing = report.get("missing_inputs")
    if isinstance(missing, list) and missing:
        labels = [_MISSING_LABELS.get(str(value), "другие необходимые денежные факты") for value in missing]
        lines.append("Не хватает: " + ", ".join(dict.fromkeys(labels)) + ".")
    if show_ltv and not any((currencies.get(currency) or {}).get("ltv_evidence") for currency in ("RUB", "XTR")):
        lines.append("До получения соответствующих фактов прибыль, CAC и LTV: не подтверждены.")
    lines.append("Остаток до комиссий и вклад после рекламы не равны прибыли. RUB и XTR отдельно; неизвестное не равно нулю.")
    lines.append("Повторная покупка пакета не доказывает продление истекающей подписки.")
    return lines
