"""Local Studio plan and first-party link bridge; no generation or publication."""
from __future__ import annotations

import re
import sqlite3
from html import escape
from typing import Any, Callable

from services.admin_permissions import VISUAL_CREATIVE_PERMISSION
from services.metrotherapy_creative_studio import (
    MetrotherapyStudioVariant, build_campaign_creative_brief, build_metrotherapy_studio_variants,
)
from services.visual_creative_capability import visual_creative_configuration_snapshot, visual_creative_country_code

_STUDIO_LABELS = {
    "night_city": "Ночной город и отражения",
    "nature_breath": "Природа, воздух и пространство",
    "warm_human": "Тёплая человеческая сцена",
}

def can_access_creative_workspace(user_id: int, *, is_owner: Callable[[int], bool] | None = None,
                                  roles: Callable[[int], set[str]] | None = None,
                                  scoped: Callable[[int, str], bool] | None = None) -> bool:
    from services.admin import is_superadmin, staff_roles, can_use_scoped_admin_permission
    uid = int(user_id)
    return bool((is_owner or is_superadmin)(uid) or (
        (roles or staff_roles)(uid) & {"admin", "marketing"}
        and (scoped or can_use_scoped_admin_permission)(uid, VISUAL_CREATIVE_PERMISSION)))


def require_workspace(actor: int) -> None:
    if not can_access_creative_workspace(actor):
        raise PermissionError("Нет доступа к Creative Studio.")

def local_concept_payload(raw: str) -> tuple[str, str]:
    text = " ".join(raw.split())
    first, _, rest = text.partition(" ")
    if first.lower() in {"image", "video"}:
        return first.lower(), rest
    return "image", text


def format_local_concept_report(variants: tuple[MetrotherapyStudioVariant, ...], *, html_mode: bool = True, status: dict[str, Any] | None = None) -> str:
    if len(variants) != 3 or any(v.safety_score < 70 or v.safety_issues for v in variants):
        raise ValueError("unsafe_metrotherapy_creative_variant")
    campaign = build_campaign_creative_brief(variants)
    def clean(value: str) -> str:
        return escape(value) if html_mode else value
    first = variants[0]
    composition = first.composition
    brand = composition["brand"]
    if not isinstance(brand, dict):
        raise ValueError("invalid_metrotherapy_brand")
    kind = "видео" if first.kind == "video" else "изображения"
    lines = [
        f"Creative Studio подготовил 3 направления для {kind} без платной AI-генерации:",
        "", f"Заголовок: {clean(str(composition['headline']))}",
        f"Текст: {clean(str(composition['body']))}", f"Призыв: {clean(str(composition['cta']))}",
        "Форматы: " + ", ".join(first.formats),
        f"ID локального эксперимента: {campaign['experiment_id']}",
        f"Коммерческая гипотеза: {campaign['hypothesis']}",
        "Цель: первая подтверждённая покупка. Контрольный вариант: №1; рекламная площадка пока не выбрана.",
        f"Окно наблюдения: {campaign['minimum_observation_hours']} ч; минимум {campaign['minimum_receipts_per_variant']} переходов на вариант.",
        "Бюджет генерации в этом задании: 0 ₽. Распределение аудитории и запуск не подтверждены.",
        f"Исходный формат: {first.brief.aspect_ratio}" +
        (f", длительность {first.brief.duration_seconds} с" if first.kind == "video" else ""),
        "Цвета: " + " / ".join(str(brand[key]) for key in ("primary_color", "accent_color", "text_color")),
        "", "Варианты для ручной подготовки:",
    ]
    for index, variant in enumerate(variants, start=1):
        label = _STUDIO_LABELS.get(str(variant.angle_id), str(variant.angle_id))
        layout = "свободная зона снизу" if variant.composition.get("layout") == "minimal_bottom" else "нижняя карточка с текстом"
        lines.append(f"{index}. {label} — {layout}. ID: {variant.variant_id}")
    lines.extend((
        "", "Не использовать медицинские процедуры, диагнозы, обещания излечения, страх или принуждение.",
        "Цена в тексте соответствует каталогу сейчас. Перед публикацией проверьте актуальные тарифы.",
        "Материалы не сгенерированы, не отправлены в рекламный кабинет и не оплачены.",
        "Для собственной публикации подготовьте измеряемую ссылку: /creative_link image|video ID_ВАРИАНТА ИСТОЧНИК НАЗНАЧЕНИЕ та же идея.",
        "Источники: organic, telegram_post, vk_post, max_post, email, partner. Назначение: telegram, vk, max или site.",
        "Ссылка не является подтверждением публикации или внешней рекламной кампании.",
        f"Отчёт по точному эксперименту: /adfunding experiment {campaign['experiment_id']} week 24 0.",
        "Все зарегистрированные эксперименты: /adfunding experiments.",
    ))
    status = status if status is not None else visual_creative_configuration_snapshot()
    if html_mode and status.get("visual_creative_ready") and status.get("visual_creative_studio_enabled") and not status.get("visual_creative_budget_blocked"):
        lines.append(f"Если внешняя генерация разрешена: /creative_pack {first.kind} 1 <та же идея>.")
    return "\n".join(lines)



_HELP = ("/creative_link image|video ID_ВАРИАНТА organic|telegram_post|vk_post|max_post|email|partner "
         "telegram|vk|max|site та же идея из /creative_concepts")


def create_studio_variant_link(actor: int, payload: str) -> dict[str, Any]:
    """Bind the exact current Studio option to an existing registered link."""
    from services.admin_ad_links import (
        _require_link_actor, available_ad_link_destinations, create_ad_link, growth_measurement_origin,
        STUDIO_LINK_SOURCES, studio_link_request_digest,
    )
    from services.commercial_funnel_contract import DESTINATION_MESSENGERS

    require_workspace(actor)
    _require_link_actor(actor)
    parts = payload.split(maxsplit=4)
    if len(parts) != 5:
        raise ValueError(_HELP)
    kind, expected, source, destination, concept = parts
    concept = " ".join(concept.split())
    if (kind not in {"image", "video"} or not re.fullmatch(r"mtv_[a-f0-9]{20}", expected)
            or source not in STUDIO_LINK_SOURCES or destination not in (*DESTINATION_MESSENGERS, "site")
            or not 1 <= len(concept) <= 1200):
        raise ValueError(_HELP)

    def verify() -> MetrotherapyStudioVariant:
        require_workspace(actor)
        _require_link_actor(actor)
        if destination not in available_ad_link_destinations() or (destination == "site" and not growth_measurement_origin()):
            raise ValueError("Назначение не настроено. Для страницы выбора нужен HTTPS.")
        variants = build_metrotherapy_studio_variants(concept, kind=kind, country_code=visual_creative_country_code())
        build_campaign_creative_brief(variants)
        current = next((v for v in variants if v.variant_id == expected), None)
        if current is None:
            raise ValueError("Вариант изменился. Откройте свежий /creative_concepts.")
        return current

    variant = verify()
    dimensions: dict[str, str | int] = {"experiment_id": variant.experiment_id, "variant_id": variant.variant_id,
                  "ad_placement": STUDIO_LINK_SOURCES[source]}
    if destination in DESTINATION_MESSENGERS:
        dimensions["destination_messenger"] = destination
    digest = studio_link_request_digest(variant.experiment_id, expected, source, destination)

    def authorize() -> None:
        current = verify()
        if current.experiment_id != variant.experiment_id:
            raise ValueError("Вариант изменился. Откройте свежий /creative_concepts.")

    result = create_ad_link(source, campaign=variant.experiment_id, creative=variant.variant_id,
                            dimensions=dimensions, request_digest=digest, authorize=authorize)
    if destination == "site":
        url = result["tracking_url"]
    else:
        url = next((row["url"] for row in result["direct_targets"] if row["platform"] == destination), "")
    if not url:
        raise ValueError("Назначение изменилось. Проверьте конфигурацию.")
    return {"link_id": result["id"], "experiment_id": variant.experiment_id, "variant_id": variant.variant_id,
            "source": source, "placement": dimensions["ad_placement"], "destination": destination, "url": url}


def is_local_creative_command(text: str) -> bool:
    return text.split(maxsplit=1)[0] in {"/creative_concepts", "/creative_link"} if text.strip() else False


def execute_local_creative_command(actor: int, text: str, *, html_mode: bool = False) -> str:
    from services.admin_ad_links import AdLinkRegistrationUnavailable

    command, _, payload = text.partition(" ")
    if command == "/creative_concepts":
        kind, concept = local_concept_payload(payload)
        try:
            require_workspace(actor)
            if not concept:
                return "Использование: /creative_concepts image|video идея рекламного материала"
            variants = build_metrotherapy_studio_variants(concept, kind=kind, country_code=visual_creative_country_code())
            require_workspace(actor)
            return format_local_concept_report(variants, html_mode=html_mode)
        except PermissionError:
            return "Недоступно."
        except (sqlite3.Error, OSError):
            return "Каталог цен временно недоступен. Повторите позже."
        except ValueError:
            return "Не удалось безопасно подготовить варианты. Проверьте цену и исключите опасные обещания лечения."
    if command != "/creative_link":
        return "Откройте /creative_concepts."
    try:
        # Only the existing local registration owner performs any write.
        item = create_studio_variant_link(actor, payload)
    except PermissionError:
        return "Недоступно."
    except (sqlite3.Error, OSError, AdLinkRegistrationUnavailable):
        return "Данные недоступны, никаких изменений."
    except ValueError as exc:
        # Never echo arbitrary concept, raw catalog or provider exception.
        if str(exc) in {_HELP, "Вариант изменился. Откройте свежий /creative_concepts.",
                        "Назначение не настроено. Для страницы выбора нужен HTTPS.",
                        "Назначение изменилось. Проверьте конфигурацию."}:
            return str(exc)
        return "Не удалось безопасно подготовить варианты. Проверьте цену и исключите опасные обещания лечения."

    def clean(value: str) -> str:
        return escape(value) if html_mode else value
    return ("✅ Локальная ссылка #" + str(item["link_id"]) + "\n"
            + "Эксперимент: " + item["experiment_id"] + "\nВариант: " + item["variant_id"]
            + "\nЗаявленный источник / площадка: " + item["source"] + " / " + item["placement"]
            + "\nНазначение: " + item["destination"] + "\n" + clean(item["url"])
            + "\nУчёт лишь после явного согласия. Публикация, внешний рекламный ID, расходы и победитель не подтверждены."
            + "\nАнализ: /adfunding experiment " + item["experiment_id"] + " week 24 0.\nВсе эксперименты: /adfunding experiments.")
