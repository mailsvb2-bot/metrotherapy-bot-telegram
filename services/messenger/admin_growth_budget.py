"""Private native command adapter to the same budget admin service.

No generic messenger user ID becomes a staff principal. A verified native
account binding to the existing Telegram staff account is required.
"""
from __future__ import annotations

from typing import Any

from core.telegram_text import telegram_report_pages

from services import admin_growth_budget_ui as budget
from services.db import db
from services.messenger.text_ui import MessengerReply


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _private_actor(platform: str, payload: dict[str, Any], extracted: dict[str, Any], text: str) -> str | None:
    if platform == "vk":
        obj = _dict(payload.get("object"))
        msg = _dict(obj.get("message"))
        sender = msg.get("from_id")
        if sender is None or str(msg.get("peer_id")) != str(sender):
            return None
        raw = msg.get("text")
    elif platform == "max":
        msg = _dict(payload.get("message"))
        sender = _dict(msg.get("sender")).get("user_id")
        if sender is None or _dict(msg.get("recipient")).get("chat_type") != "dialog":
            return None
        raw = _dict(msg.get("body")).get("text") or msg.get("text")
    else:
        return None
    if str(sender) != str(extracted.get("external_user_id")) or not isinstance(raw, str) or raw.strip() != text.strip():
        return None
    return str(sender)


def _staff_actor(platform: str, external: str, *, admin_only: bool = True, require_active: bool = False) -> int | None:
    from services.admin import is_platform_admin

    with db() as conn:
        row = conn.execute(
            """SELECT i.account_id FROM account_channel_identities i JOIN account_channel_identities t
               ON t.account_id=i.account_id AND t.platform='telegram'
               WHERE i.platform=? AND i.external_user_id=? AND COALESCE(i.verified_at,'')<>''
               AND t.external_user_id=CAST(i.account_id AS TEXT)
               AND (?=0 OR EXISTS(SELECT 1 FROM accounts a WHERE a.account_id=i.account_id AND a.status='active'))
               LIMIT 2""", (platform, external, int(require_active)),
        ).fetchall()
    if len(row) != 1:
        return None
    actor = int(row[0][0])
    return actor if not admin_only or is_platform_admin(actor) else None


def _funding_read_response(platform: str, external: str, actor: int, result: str) -> str | None:
    if _staff_actor(platform, external, require_active=True) != actor:
        return None
    from services.growth_funding_requests import _actor as require_funding_owner
    try:
        require_funding_owner(actor)
    except PermissionError:
        return "Нет права на это действие."
    return result


def handle_native_budget_command(*, platform: str, payload: dict[str, Any], extracted: dict[str, Any],
                                 text: str) -> tuple[int, list[MessengerReply]] | None:
    """Only specific authenticated private commands; no profile linking writes."""
    budget_command = text == "/adbudget" or text.startswith("/adbudget ")
    from services.admin_growth_funding_intent import execute_intent, is_intent_command, is_owner_funding_read, native_source_id, funding_autopilot_period, funding_direct_review_parameters, funding_conversion_hub_period, funding_creative_review_parameters, funding_experiment_parameters, funding_experiment_action_parameters, funding_experiment_catalog_cursor, funding_funnel_period

    from services.admin_creative_planning import is_local_creative_command, execute_local_creative_command
    from services.admin_growth_materials import is_materials_command, execute_materials_command
    materials_command = is_materials_command(text)
    creative_command = is_local_creative_command(text)
    funding_intent = is_intent_command(text)
    autopilot_period = funding_autopilot_period(text)
    direct_review = funding_direct_review_parameters(text)
    creative_review = funding_creative_review_parameters(text)
    experiment_review = funding_experiment_parameters(text)
    experiment_action = funding_experiment_action_parameters(text)
    experiment_catalog = funding_experiment_catalog_cursor(text)
    studio_read = experiment_catalog is not None or bool(experiment_review) or bool(experiment_action)
    hub_period = funding_conversion_hub_period(text)
    funnel_period = funding_funnel_period(text)
    ad_probe = None
    if text.startswith("/adconnect"):
        from services.growth_provider_readiness import connection_probe

        ad_probe = connection_probe(text)
    shared_command = (bool(autopilot_period) or bool(direct_review) or bool(hub_period) or bool(creative_review) or studio_read
                      or text in {"/adfunding", "/adfunding balance", "/adfunding forecast", "/adfunding vk"}
                      or ad_probe is not None or funding_intent)
    if not (budget_command or shared_command or creative_command or materials_command or funnel_period):
        return None
    external = _private_actor(platform, payload, extracted, text)
    if external is None:
        return None
    owner_funding_read = is_owner_funding_read(text)
    actor = (_staff_actor(platform, external, require_active=True) if owner_funding_read or studio_read else
             _staff_actor(platform, external, admin_only=not (creative_command or materials_command or funnel_period)))
    if actor is None:
        return None
    if funnel_period:
        from services.funnel_analytics import build_owner_funnel_report
        from sqlite3 import Error as DatabaseError

        try:
            result = build_owner_funnel_report(funnel_period,staff_id=actor)
        except PermissionError:
            result = "Нет права на отчёт конверсии."
        except (ValueError, OSError, DatabaseError):
            result = "Доказательства воронки недоступны. Это не ноль переходов."
        if _staff_actor(platform, external, admin_only=False) != actor:
            return None
        return actor, [MessengerReply(text=page) for page in telegram_report_pages(result)]
    if materials_command:
        result = execute_materials_command(actor, text)
        # Do not disclose a long-read report to an identity detached while
        # the canonical owner was checking the provider/cabinet.
        if _staff_actor(platform, external, admin_only=False) != actor:
            return None
        return actor, [MessengerReply(text=page) for page in telegram_report_pages(result)]
    if creative_command:
        result = execute_local_creative_command(actor, text)
        return actor, [MessengerReply(text=page) for page in telegram_report_pages(result)]
    if funding_intent:
        if text.split(maxsplit=2)[1] in {"notify", "budget-notify"}:
            result = execute_intent(actor, platform, text, native_source_id(platform, payload, external), private_recipient=external)
        else:
            result = execute_intent(actor, platform, text, native_source_id(platform, payload, external))
        # A long private owner read cannot escape an account detachment, role
        # change, or inactive identity before the response is constructed.
        if owner_funding_read:
            checked = _funding_read_response(platform, external, actor, result)
            if checked is None:
                return None
            result = checked
        return actor, [MessengerReply(text=page, meta={"commercial_surface": "advertising_funding"}) for page in telegram_report_pages(result)]
    if shared_command:
        from services.growth_funding_requests import FundingRequestBlocked
        from services.admin_growth_funding_ui import read_funding_view, format_funding_view
        from services.growth_provider_readiness import build_provider_readiness_snapshot, format_provider_readiness
        try:
            if hub_period:
                from services.growth_conversion_runtime_report import build_owner_conversion_hub_report
                result = build_owner_conversion_hub_report(hub_period, staff_id=actor)
            elif experiment_catalog is not None:
                from services.growth_conversion_runtime_report import build_studio_experiment_catalog
                from sqlite3 import Error as DatabaseError
                try:
                    result, _ = build_studio_experiment_catalog(staff_id=actor, before=experiment_catalog)
                except DatabaseError:
                    result = "Данные недоступны, никаких изменений."
            elif experiment_action:
                from services.growth_conversion_runtime_report import build_studio_experiment_report
                parameters, card_id = experiment_action
                result = build_studio_experiment_report(staff_id=actor, parameters=parameters, action_view=True, card_id=card_id)
            elif experiment_review:
                from services.growth_conversion_runtime_report import build_studio_experiment_report
                result = build_studio_experiment_report(staff_id=actor, parameters=experiment_review)
            elif creative_review:
                from services.growth_conversion_runtime_report import build_native_creative_review
                result = build_native_creative_review(staff_id=actor, parameters=creative_review)
            elif direct_review:
                from services.growth_conversion_runtime_report import build_native_direct_review
                result = build_native_direct_review(staff_id=actor, parameters=direct_review)
            elif autopilot_period:
                from services.growth_autopilot import build_owner_autopilot_report
                result = build_owner_autopilot_report(actor, autopilot_period)
            elif text.startswith("/adfunding"):
                result = format_funding_view(read_funding_view(actor, probe_direct=text.endswith(" balance"), probe_forecast=text.endswith(" forecast"), probe_vk=text=="/adfunding vk"))
            else:
                if ad_probe is None:
                    return None
                result = format_provider_readiness(build_provider_readiness_snapshot(actor, ad_probe))
                result += "\n\n/adconnect direct · /adconnect metrika · /adconnect vk · /adconnect vk report · /adconnect vk history · /adfunding"
        except PermissionError:
            result = "Нет права на это действие."
        except (FundingRequestBlocked, ValueError, OSError):
            result = "Данные недоступны, никаких изменений."
        if owner_funding_read:
            checked = _funding_read_response(platform, external, actor, result)
            if checked is None:
                return None
            result = checked
        if studio_read:
            if _staff_actor(platform, external, require_active=True) != actor:
                return None
            from services.growth_conversion_runtime_report import authorize_studio_experiment
            try:
                authorize_studio_experiment(actor)
            except PermissionError:
                result = "Нет права на это действие."
        if text.startswith("/adfunding"):
            return actor, [MessengerReply(text=page, meta={"commercial_surface": "advertising_funding"}) for page in telegram_report_pages(result)]
        return actor, [MessengerReply(text=page) for page in telegram_report_pages(result)]
    if budget.is_safe_campaign_command(text):
        result = budget.execute_safe_campaign_command(actor, platform, text)
        return actor, [MessengerReply(text=page) for page in telegram_report_pages(result)]
    args = text.split(maxsplit=2)
    op = args[1] if len(args) > 1 else "menu"
    value = args[2] if len(args) > 2 else ""
    try:
        if op in {"menu", "expenses", "allocations", "history"} and not value:
            result = budget.format_snapshot(budget.read_snapshot(actor), view=op)
            result += ("\n\nКоманды: /adbudget set 5000,50 · /adbudget expenses · /adbudget allocations"
                       " · /adbudget history · /adbudget stop · /adbudget pauseall · /adbudget stopstatus · /adbudget campaign-preview pause ID · /adbudget unblock · /adbudget cap day 1000 · /adfunding · /adconnect · /admaterials · /adfunding funnel")
        elif op == "stopstatus" and value in {"", "1", "2", "3", "4"}:
            result = budget.format_stop_status(budget.read_stop_status(actor, int(value or "1")-1))
            result += "\n\nСтраницы сохранённых планов: /adbudget stopstatus 1 … 4."
        elif op == "cap" and value:
            selector, amount = budget.parse_limit(value)
            preview, token = budget.make_preview(actor, platform, action="cap", amount=amount, selector=selector)
            result = preview + "\n\nДля подтверждения отправьте точно:\n/adbudget confirm " + token
        elif op in {"set", "stop", "unblock", "pauseall"}:
            if (op == "set") != bool(value):
                raise budget.BudgetAdminError("Команда: /adbudget set 5000,50")
            preview, token = budget.make_preview(actor, platform, action=op,
                                                amount=budget.parse_amount(value) if op == "set" else None)
            result = preview + "\n\nДля подтверждения отправьте точно:\n/adbudget confirm " + token
        elif op == "confirm" and value:
            result = budget.format_confirmation_result(budget.confirm(actor, platform, value))
        else:
            result = "Откройте /adbudget."
    except PermissionError:
        result = "Нет права на это действие."
    except budget.BudgetAdminError as exc:
        result = str(exc)
    return actor, [MessengerReply(text=page) for page in telegram_report_pages(result)]
