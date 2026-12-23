from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Literal, TypedDict

from services.ai.client import OpenAIClient
from services.ai.policy import admin_marketing_system_prompt
from services.growth_yandex_campaigns import validate_ad_copy

log = logging.getLogger(__name__)


def _fallback_variants(context: str, goal: str, tone: str) -> tuple[str, str]:
    # Детерминированные шаблоны без внешних сервисов.
    clean_goal = goal.strip() or "продолжить пользоваться сервисом"
    clean_context = context.strip() or "человек уже познакомился с Метротерапией"
    a = (
        f"{clean_context}\n\n"
        f"Если вам откликается этот формат, можно сделать следующий шаг: {clean_goal}. "
        "Без спешки — выберите то, что сейчас действительно удобно."
    )
    b = (
        f"{clean_context}\n\n"
        f"Можно продолжить в своём темпе: {clean_goal}. "
        "Метротерапия останется рядом как спокойная аудиопрактика для дороги и повседневного ритма."
    )
    return a, b


def generate_ab_texts(*, context: str, goal: str, tone: str = "спокойный, уважительный, простой") -> tuple[str, str]:
    """Generate two safe text variants for admin-managed funnel steps.

    AI is used only as an admin text helper. It must not act as a therapist,
    diagnose, promise treatment outcomes, or generate medical claims.
    If AI is disabled, no provider is configured, or the request fails,
    deterministic fallback variants are returned.
    """

    client = OpenAIClient.from_settings()
    if not client:
        return _fallback_variants(context, goal, tone)

    system = admin_marketing_system_prompt(task="написать два коротких понятных сообщения для пользователя")
    user = (
        "Напиши два разных варианта сообщения для пользователя Метротерапии.\n\n"
        "Важно:\n"
        "• пиши по-русски, простыми словами;\n"
        "• не используй слова: автоворонка, оффер, лид, конверсия, A/B, сегмент, триггер;\n"
        "• не обещай лечение, терапевтический эффект, диагноз или медицинский результат;\n"
        "• не дави на человека и не пугай;\n"
        "• текст должен звучать как спокойное человеческое сообщение.\n\n"
        f"О чём сообщение:\n{context}\n\n"
        f"Что человек должен сделать после сообщения:\n{goal}\n\n"
        f"Тон:\n{tone}\n\n"
        "Верни строго JSON: {\"A\":\"...\",\"B\":\"...\"}. "
        "Без markdown и без дополнительных пояснений."
    )

    text = client.chat(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=0.7,
        max_tokens=500,
    )
    if not text:
        return _fallback_variants(context, goal, tone)

    try:
        obj = json.loads(text)
        a = str(obj.get("A", "")).strip()
        b = str(obj.get("B", "")).strip()
        if a and b:
            return a, b
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError) as exc:
        log.warning("ai_copywriter_bad_response", extra={"error_type": type(exc).__name__})

    return _fallback_variants(context, goal, tone)


def suggest_direct_ads() -> list[DirectAdIdea]:
    """Suggest campaign concepts and copy, without any account or customer data."""
    client = OpenAIClient.from_settings()
    if client is None:
        return []
    try:
        raw = client.chat(
            messages=[
                {"role": "system", "content": admin_marketing_system_prompt(
                    task="предложить две разные рекламные кампании и объявления для Яндекс Директа"
                )},
                {"role": "user", "content": (
                    "Метротерапия предлагает аудиопрактики для повседневной жизни. "
                    "Предложи два разных сценария знакомства с сервисом, например для дороги и для перерыва. "
                    "Не выдумывай цену, скидки, отзывы, свойства, статистику и результаты. Не обещай лечение. "
                    "Не задавай бюджет, регион, даты, ставки, ссылки и аудитории по состоянию здоровья. "
                    "Верни только JSON-массив из двух объектов: "
                    '{"name":"название кампании","angle":"зачем её тестировать",'
                    '"keyword":"ключевая фраза 1–7 слов без операторов",'
                    '"title":"заголовок до 56 символов","text":"текст до 81 символа"}. '
                    "Название до 80 символов, объяснение до 120."
                )},
            ],
            temperature=0.6,
            max_tokens=650,
        )
    except (AttributeError, OSError, TypeError, ValueError, RecursionError) as exc:
        log.warning("ai_copywriter_direct_provider_error", extra={"error_type": type(exc).__name__})
        return []
    if not isinstance(raw, str) or not raw or len(raw) > 4000:
        return []
    try:
        ideas = json.loads(raw)
        if not isinstance(ideas, list) or len(ideas) != 2:
            return []
        first, second = (validate_direct_ad_idea(item) for item in ideas)
        fields: tuple[Literal["name", "title", "text", "keyword"], ...] = ("name", "title", "text", "keyword")
        if any(first[key].casefold() == second[key].casefold() for key in fields):
            return []
        return [first, second]
    except (ValueError, TypeError, RecursionError):
        log.warning("ai_copywriter_invalid_direct_ideas")
        return []


class DirectAdIdea(TypedDict):
    name: str
    angle: str
    keyword: str
    title: str
    text: str


def validate_direct_ad_idea(value: object) -> DirectAdIdea:
    fields = ("name", "angle", "keyword", "title", "text")
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError("Unexpected idea shape")
    cleaned = []
    for field in fields:
        raw = value[field]
        if not isinstance(raw, str) or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in raw):
            raise ValueError("Unexpected idea field")
        line = " ".join(raw.split())
        if not line or line.startswith("/") or re.search(r"[<>#{}@₽]|https?[:/]|www\.|\d", line, re.I):
            raise ValueError("Unsupported idea field")
        cleaned.append(line)
    name, angle, keyword, title, text = cleaned
    if len(name) > 80 or len(angle) > 120:
        raise ValueError("Idea exceeds length limit")
    if re.search(r"леч[еи]|излеч|исцел|диагноз|депресси|паническ|гаранти|бесплат|скидк|отзыв",
                 " ".join(cleaned), re.I):
        raise ValueError("Unsupported claim")
    keyword, title, text = validate_ad_copy(keyword, title, text)
    return DirectAdIdea(name=name, angle=angle, keyword=keyword, title=title, text=text)
