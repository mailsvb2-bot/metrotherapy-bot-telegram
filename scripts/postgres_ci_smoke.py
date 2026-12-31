from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import settings
from runtime import messenger_vk_sender
from runtime.messenger_webhooks import _register_vk_routes
from services.accounts.audio_progress import get_audio_state, mark_audio_completed, mark_audio_sent
from services.accounts.identity import ensure_account, resolve_account_for_identity
from services.admin_growth_ops import read_payment_evidence_in_conn
from services.db import db
from services.db.runtime import CONFIG
from services.messenger.bridge import consume_bridge_token_and_link, issue_bridge_token
from services.messenger import delivery_outbox
from services.migrations.postgres_account_width_v1 import ACCOUNT_REFERENCES
from services.migrations.postgres_referral_identity_width_v1 import REFERRAL_REFERENCES
from services.payments.reconciliation import ReconciliationResult, record_yookassa_webhook
from services.payments.retry_queue import (
    claim_due_payment_retries,
    enqueue_verified_payment_retry,
)
from services.payments.telegram_stars import (
    build_stars_payload,
    record_successful_stars_payment,
)
from services.payments.telegram_stars_refunds import (
    cancel_prepared_stars_refund,
    complete_stars_refund,
    claim_stars_refund_attempt,
    mark_stars_refund_provider_succeeded,
    prepare_stars_refund,
    preview_stars_refund,
)
from services.payments.yookassa_quotes import (
    QUOTE_VERSION, CheckoutQuote, bind_checkout_payment, reserve_checkout_quote,
)
from services.practice_package_prices import change_price, current_price
from services.practice_token_contract import package_by_id, telegram_stars_price, telegram_stars_pricing_mode
from services.practice_tokens import get_wallet, grant_tokens, grant_tokens_for_payment
from services.schema import init_db


def _enabled(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _assert_ci_guardrails() -> None:
    if not _enabled("POSTGRES_CI_SMOKE"):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED explicit POSTGRES_CI_SMOKE=1 is required")
    if (os.getenv("APP_ENV") or "").strip().lower() in {"prod", "production"}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refuses production environment")
    if not CONFIG.uses_postgres:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED active engine is not Postgres")


async def _exercise_vk_callback(user_id: int, *, rejected_attachment: str | None = None) -> int:
    external_id = str(user_id)
    group_id = 123456
    secret = "local-ci-fixture-only"
    event = {
        "type": "message_new",
        "event_id": uuid.uuid4().hex,
        "group_id": group_id,
        "secret": secret,
        "object": {"message": {"id": 1, "from_id": user_id, "peer_id": user_id, "text": "/start"}},
    }
    sent: list[tuple[str, str, str | None]] = []
    attached: list[tuple[str, str]] = []
    uploaded: list[str] = []
    rejected: list[tuple[str, int]] = []
    audio_random_ids: list[int] = []
    upload_url = "https://vk-smoke.invalid/upload"
    doc_id = 43 if rejected_attachment else 42
    provider_attachment = f"doc{-group_id}_{doc_id}"

    def vk_form_request(url: str, params: dict[str, Any]) -> dict[str, Any]:
        method = url.rsplit("/", 1)[-1]
        if method == "messages.send":
            if rejected_attachment and params.get("attachment") == rejected_attachment:
                rejected.append((params["user_id"], params["random_id"]))
                return {"error": {"error_code": 100, "error_msg": "invalid attachment"}}
            sent.append((params["user_id"], params["message"], params.get("keyboard")))
            if "attachment" in params:
                attached.append((params["user_id"], params["attachment"]))
                audio_random_ids.append(params["random_id"])
        elif method == "docs.getMessagesUploadServer":
            assert params["peer_id"] == external_id and params["type"] == "audio_message"
            return {"response": {"upload_url": upload_url}}
        elif method == "docs.save":
            assert params["file"] == "local-vk-upload"
            return {"response": {"audio_message": {"owner_id": -group_id, "id": doc_id}}}
        elif method != "messages.sendMessageEventAnswer":
            raise AssertionError(f"Unexpected VK method: {method}")
        return {"response": 1}

    def vk_multipart_upload(url: str, *, field_name: str, path: Path) -> dict[str, str]:
        assert url == upload_url and field_name == "file"
        with path.open("rb") as stream:
            assert stream.read(4) == b"OggS"
        uploaded.append(path.name)
        return {"file": "local-vk-upload"}

    def button(action: str, *, suffix: str = "") -> tuple[str, str]:
        for recipient, _message, keyboard in reversed(sent):
            if recipient != external_id or not keyboard:
                continue
            for row in json.loads(keyboard)["buttons"]:
                for item in row:
                    raw = item["action"].get("payload")
                    if not raw:
                        continue
                    command = json.loads(raw).get("command", "")
                    matches = command.startswith(action) and command.endswith(suffix) if suffix else command == action
                    if matches:
                        return item["action"]["type"], raw
        raise SystemExit(f"POSTGRES_CI_SMOKE_FAILED VK missing button for {action}")

    app = web.Application()
    _register_vk_routes(app)
    with (
        patch.object(settings, "VK_GROUP_ID", str(group_id)),
        patch.object(settings, "VK_SECRET", secret),
        patch.object(settings, "VK_CONFIRMATION_TOKEN", "local-ci-confirmation"),
        patch.object(settings, "VK_GROUP_TOKEN", "local-ci-token"),
        patch.object(messenger_vk_sender, "form_request", vk_form_request),
        patch.object(messenger_vk_sender, "multipart_upload", vk_multipart_upload),
    ):
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/webhooks/vk", json={**event, "type": "confirmation"})
            if response.status != 200 or await response.text() != "local-ci-confirmation":
                raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK callback confirmation")

            async def visit(message_id: int, *, text: str = "", pressed: tuple[str, str] | None = None) -> int:
                sent.clear()
                event_id = uuid.uuid4().hex
                delivery = {**event, "event_id": event_id}
                if pressed is not None and pressed[0] == "callback":
                    delivery.update(
                        type="message_event",
                        object={"event_id": event_id, "user_id": user_id, "peer_id": user_id, "payload": json.loads(pressed[1])},
                    )
                else:
                    message: dict[str, Any] = {"id": message_id, "from_id": user_id, "peer_id": user_id, "text": text}
                    if pressed is not None:
                        message["payload"] = pressed[1]
                    delivery["object"] = {"message": message}
                # Retries of one event must not skip the next real visit.
                for _ in range(2):
                    response = await client.post("/webhooks/vk", json=delivery)
                    if response.status != 200 or await response.text() != "ok":
                        raise SystemExit(f"POSTGRES_CI_SMOKE_FAILED VK callback {message_id} HTTP {response.status}")

                claimed = delivery_outbox.claim_due_deliveries(limit=2)
                if len(claimed) != 1 or claimed[0].platform != "vk" or claimed[0].external_user_id != external_id:
                    raise SystemExit(f"POSTGRES_CI_SMOKE_FAILED VK callback {message_id} did not queue exactly one delivery")
                await delivery_outbox._deliver_one(claimed[0])
                if delivery_outbox.claim_due_deliveries(limit=2):
                    raise SystemExit(f"POSTGRES_CI_SMOKE_FAILED VK callback {message_id} left a duplicate delivery")
                return claimed[0].canonical_user_id

            account_ids = set()
            for message_id in (1, 2):
                account_ids.add(await visit(message_id, text="/start"))
                menus = sum(bool(to == external_id and "Главное меню" in message and keyboard) for to, message, keyboard in sent)
                if menus != 1:
                    raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK callback did not deliver the menu exactly once")

            # Click the actual VK keyboard payloads instead of invoking mood services.
            account_ids.add(await visit(3, pressed=button("demo")))
            account_ids.add(await visit(4, pressed=button("demo_work")))
            account_ids.add(await visit(5, pressed=button("mood:pre:", suffix=":-4")))
            if set(uploaded) != {"work.ogg"} or attached != [(external_id, provider_attachment)]:
                raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK free practice did not send exactly one audio attachment")
            if rejected_attachment and (
                len(audio_random_ids) != 1 or rejected != [(external_id, audio_random_ids[0])]
            ):
                raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK did not recover rejected cached audio in the same delivery")
            account_ids.add(await visit(6, pressed=button("done")))
            account_ids.add(await visit(7, pressed=button("mood:post:", suffix=":3")))
            if len(attached) != 1 or not any("-4 → +3" in msg for _, msg, _ in sent):
                raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK post-score did not complete the same demo")

    account_id = resolve_account_for_identity("vk", external_id, allow_create=False)
    if account_id is None or account_ids != {account_id}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK callback stable identity")
    with db() as conn:
        rows = conn.execute(
            "SELECT pre_score, post_score, audio_sent FROM mood_sessions WHERE user_id=? AND source='demo'",
            (account_id,),
        ).fetchall()
    if [tuple(row[key] for key in ("pre_score", "post_score", "audio_sent")) for row in rows] != [(-4, 3, 1)]:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK demo scores were not saved once")
    wallet = get_wallet(account_id)
    if wallet.available_tokens or wallet.used_tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK free practice touched the wallet")
    return account_id


def _exercise_wide_messenger_account() -> None:
    # Fresh and upgraded Postgres must both accept IDs beyond signed int32.
    with db() as conn:
        for table, columns in {**ACCOUNT_REFERENCES, **REFERRAL_REFERENCES}.items():
            rows = conn.execute(
                """SELECT column_name, data_type FROM information_schema.columns
                WHERE table_schema=current_schema() AND table_name=?""".strip(),
                (table,),
            ).fetchall()
            types = {row["column_name"]: row["data_type"] for row in rows}
            if any(types.get(column) != "bigint" for column in columns):
                raise SystemExit(f"POSTGRES_CI_SMOKE_FAILED narrow account reference in {table}")

    user_id = 700_000_000 + (uuid.uuid4().int % 100_000_000)
    first_listener = asyncio.run(_exercise_vk_callback(user_id))
    # A second listener must still get the practice when VK rejects the cached
    # attachment. It is re-uploaded in the same logical delivery, not queued twice.
    account_id = asyncio.run(_exercise_vk_callback(user_id + 100_000_000, rejected_attachment="doc-123456_42"))
    if account_id == first_listener:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK listeners share an account")
    vk_user = str(user_id + 100_000_000)
    if account_id <= 2_147_483_647:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED VK start did not exercise a wide account")
    mark_audio_sent(account_id, 1, platform="vk", external_user_id=vk_user)
    state = mark_audio_completed(account_id, 1, platform="vk")
    if state.last_completed_audio_no != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED wide account progress")

    token = issue_bridge_token(account_id, target_platform="max", created_from_platform="vk")
    max_user = str(user_id + 1_000_000_000)
    linked = consume_bridge_token_and_link(token, platform="max", external_user_id=max_user)
    if linked is None or linked.canonical_user_id != account_id:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED wide account bridge")
    max_account = resolve_account_for_identity("max", max_user, allow_create=False)
    if max_account != account_id or get_audio_state(max_account).last_completed_audio_no != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED MAX did not read the completed VK practice")
    if consume_bridge_token_and_link(token, platform="max", external_user_id=max_user) is not None:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED wide account bridge consumed twice")

    # A linked canonical sender must refer all three new recipients without
    # truncation or duplicate credit. Reader accepts V2 with issuance off.
    from services.messenger.entrypoints import register_user_entry
    from services.referrals import get_referrer, read_referral_actor, referral_payload_for_actor

    actor = read_referral_actor("max", max_user)
    assert actor is not None and actor.account_id == account_id
    with patch.dict(os.environ, {"REFERRAL_CANONICAL_LINKS_ENABLED": "0"}):
        assert referral_payload_for_actor(actor) == f"ref_{account_id}"
        for index, platform in enumerate(("telegram", "vk", "max")):
            external = user_id + 1_100_000_000 + index
            entry = register_user_entry(external, platform=platform, external_user_id=str(external),
                                        start_payload=f"ref_v2_{account_id}")
            assert entry.referral_applied and get_referrer(entry.user_id) == account_id
            repeat = register_user_entry(external, platform=platform, external_user_id=str(external),
                                         start_payload=f"ref_v2_{first_listener}")
            assert not repeat.referral_applied and get_referrer(entry.user_id) == account_id
    with db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_id=? AND reward_given=0", (account_id,),
        ).fetchone()[0] == 3
    print("POSTGRES_CI_WIDE_REFERRAL_OWNER_OK")


def _growth_money() -> dict[str, Any]:
    with db() as conn:
        money, _ = read_payment_evidence_in_conn(conn, start=None)
    return money


def _exercise_payment_and_refund() -> tuple[int, str]:
    suffix = uuid.uuid4().hex
    user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
    charge_id = f"postgres-ci-stars-{suffix}"
    package_id = "practice_start_7"
    package = package_by_id(package_id)
    payload = build_stars_payload(buyer_user_id=user_id, package_id=package_id)
    amount = telegram_stars_price(package_id)
    before_money = _growth_money()

    first = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency="XTR",
        telegram_charge_id=charge_id,
    )
    duplicate = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency="XTR",
        telegram_charge_id=charge_id,
    )
    if first.duplicate or not duplicate.duplicate:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED Stars idempotency contract")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED token grant contract")

    plan = preview_stars_refund(charge_id)
    if not plan.refundable or plan.tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund preflight contract")
    prepared = prepare_stars_refund(charge_id, requested_by=user_id)
    if prepared.status != "prepared" or get_wallet(user_id).available_tokens != 0:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund hold contract")
    cancel_prepared_stars_refund(charge_id, error="ci_provider_not_called")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund hold rollback contract")
    after_money = _growth_money()
    if (after_money["stars_units"] - before_money["stars_units"] != amount
            or after_money["revenue_minor"] != before_money["revenue_minor"]
            or after_money["payments"] - before_money["payments"] != 1
            or after_money["fulfillment_review_count"] != before_money["fulfillment_review_count"]):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED Growth Stars denomination/fulfillment evidence")
    reference = "xtr:" + hashlib.sha256(charge_id.encode("utf-8")).hexdigest()
    with db() as conn:
        conversions = conn.execute(
            """SELECT conversion_type, currency, amount_minor, dispatch_allowed, target_provider
               FROM growth_conversion_outbox WHERE source_platform='telegram_stars' AND external_event_id=?""",
            (reference,),
        ).fetchall()
    if (len(conversions) != 1 or conversions[0]["conversion_type"] != "payment_success"
            or conversions[0]["currency"] != "XTR" or int(conversions[0]["amount_minor"]) != amount
            or conversions[0]["dispatch_allowed"] or conversions[0]["target_provider"] != "none"):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED Stars conversion idempotency and isolation")
    print("POSTGRES_CI_GROWTH_STARS_EVIDENCE_OK")
    return user_id, charge_id


def _exercise_concurrent_refunded_payment_replay() -> None:
    user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
    charge_id = f"postgres-ci-refund-replay-{uuid.uuid4().hex}"
    package_id = "practice_start_7"
    payload = build_stars_payload(buyer_user_id=user_id, package_id=package_id)
    amount = telegram_stars_price(package_id)

    def pay():
        return record_successful_stars_payment(
            user_id=user_id, payload=payload, total_amount=amount,
            currency="XTR", telegram_charge_id=charge_id,
        )

    pay()
    prepare_stars_refund(charge_id, requested_by=user_id)
    # This is synthetic provider evidence on the disposable CI database,
    # never an actual refund call.
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    barrier = Barrier(4)

    def run(index: int) -> str:
        barrier.wait()
        if index == 0:
            return complete_stars_refund(charge_id).status
        return pay().refund_status

    with ThreadPoolExecutor(max_workers=4) as pool:
        dispositions = list(pool.map(run, range(4)))
    if dispositions[0] != "completed" or any(s not in {"provider_refunded", "completed"} for s in dispositions[1:]):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refunded payment replay disposition")
    if pay().refund_status != "completed" or get_wallet(user_id).available_tokens != 0:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refunded payment replay wallet")
    with db() as conn:
        row = conn.execute(
            "SELECT provider_status,processing_status FROM payments WHERE telegram_charge_id=?", (charge_id,)
        ).fetchone()
    if row["provider_status"] != "refunded" or row["processing_status"] != "refunded":
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund state reverted by duplicate payment")
    with db() as conn:
        conversion_count = conn.execute(
            "SELECT COUNT(*) AS n FROM growth_conversion_outbox WHERE source_platform='telegram_stars' AND external_event_id=?",
            ("xtr:" + hashlib.sha256(charge_id.encode("utf-8")).hexdigest(),),
        ).fetchone()
    if int(conversion_count["n"]) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refunded payment replay changed gross conversion count")
    print("POSTGRES_CI_REFUNDED_STARS_REPLAY_OK")


def _exercise_concurrent_payment_grant() -> None:
    user_id = 8_500_000_000 + (uuid.uuid4().int % 1_000_000_000)
    payment_id = f"postgres-ci-concurrent-{uuid.uuid4().hex}"
    package_id = "practice_start_7"
    package = package_by_id(package_id)
    ensure_account(user_id)

    def grant_once() -> bool:
        inserted, _wallet, _ledger_id = grant_tokens_for_payment(
            provider="postgres_ci",
            provider_payment_id=payment_id,
            user_id=user_id,
            package_id=package_id,
            source="postgres_concurrency_probe",
        )
        return bool(inserted)

    with ThreadPoolExecutor(max_workers=4) as pool:
        inserted_flags = list(pool.map(lambda _: grant_once(), range(4)))

    if sum(1 for item in inserted_flags if item) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent payment claim contract")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent payment wallet contract")
    with db() as conn:
        grant_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM payment_token_grants WHERE provider=? AND provider_payment_id=?",
                ("postgres_ci", payment_id),
            ).fetchone()["n"]
        )
        lot_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM practice_token_lots WHERE provider=? AND provider_payment_id=?",
                ("postgres_ci", payment_id),
            ).fetchone()["n"]
        )
    if grant_count != 1 or lot_count != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent payment provenance contract")


def _exercise_concurrent_distinct_wallet_credits() -> None:
    user_id = 9_500_000_000 + (uuid.uuid4().int % 1_000_000_000)
    suffix = uuid.uuid4().hex
    provider = "postgres_ci"
    payment_id = f"postgres-ci-wallet-payment-{suffix}"
    manual_key = f"postgres-ci-wallet-manual-{suffix}"
    package_id = "practice_start_7"
    paid_tokens = package_by_id(package_id).tokens
    ensure_account(user_id)
    get_wallet(user_id)  # Test concurrent credits to an existing wallet, not first-time creation.
    start = Barrier(3, timeout=15)

    def pay() -> tuple[bool, int | None]:
        start.wait()
        inserted, _, ledger_id = grant_tokens_for_payment(
            user_id=user_id, provider=provider, provider_payment_id=payment_id, package_id=package_id,
        )
        return inserted, ledger_id

    def manual() -> tuple[bool, int | None]:
        start.wait()
        inserted, _, ledger_id = grant_tokens(
            user_id, package_id=package_id, amount=4, idempotency_key=manual_key,
        )
        return inserted, ledger_id

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(manual), pool.submit(pay), pool.submit(pay)]
        (manual_added, manual_id), *payments = [future.result() for future in futures]

    if not manual_added or sum(added for added, _ in payments) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet credit applied count")
    payment_ledger_id = payments[0][1]
    if payment_ledger_id is None or any(ledger_id != payment_ledger_id for _, ledger_id in payments):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet payment replay ledger")
    total = 4 + paid_tokens
    wallet = get_wallet(user_id)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, amount, balance_after FROM practice_ledger WHERE user_id=? ORDER BY id", (wallet.user_id,),
        ).fetchall()
        lots = conn.execute(
            "SELECT granted_tokens FROM practice_token_lots WHERE user_id=?", (wallet.user_id,),
        ).fetchall()
        receipt = conn.execute(
            "SELECT ledger_id, tokens_granted FROM payment_token_grants WHERE provider=? AND provider_payment_id=?",
            (provider, payment_id),
        ).fetchone()
    if wallet.available_tokens != total or sorted(row["granted_tokens"] for row in lots) != sorted((4, paid_tokens)):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet balance and lots")
    if len(rows) != 2 or {row["id"]: row["amount"] for row in rows} != {manual_id: 4, payment_ledger_id: paid_tokens}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet ledger amounts")
    if rows[0]["balance_after"] != rows[0]["amount"] or rows[1]["balance_after"] != total:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet ledger running balance")
    if not receipt or (receipt["ledger_id"], receipt["tokens_granted"]) != (payment_ledger_id, paid_tokens):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet receipt")


def _exercise_payment_retry_claim_concurrency() -> None:
    payment_id = f"postgres-ci-payment-retry-{uuid.uuid4().hex}"
    payload = {
        "event": "payment.succeeded",
        "object": {
            "id": payment_id,
            "status": "succeeded",
            "amount": {"value": "2499.00", "currency": "RUB"},
            "metadata": {
                "project": "metrotherapy",
                "user_id": "885099",
                "source": "max",
                "kind": "tokens",
                "package_id": "practice_start_7",
            },
        },
    }
    result = ReconciliationResult(
        ok=True,
        provider="yookassa",
        provider_payment_id=payment_id,
        status="succeeded",
        event="payment.succeeded",
        inserted=False,
        problem="practice_grant_failed:RuntimeError",
        processing_status="action_required",
        side_effects_done=False,
    )
    enqueue_verified_payment_retry(payload, result)

    def claim_once() -> list[int]:
        return [item.id for item in claim_due_payment_retries(limit=1)]

    with ThreadPoolExecutor(max_workers=4) as pool:
        claimed_groups = list(pool.map(lambda _: claim_once(), range(4)))
    claimed_ids = [item for group in claimed_groups for item in group]
    if len(claimed_ids) != 1 or len(set(claimed_ids)) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED payment retry SKIP LOCKED contract")

    with db() as conn:
        row = conn.execute(
            "SELECT status,lock_token FROM payment_reconciliation_retry WHERE provider=? AND provider_payment_id=?",
            ("yookassa", payment_id),
        ).fetchone()
        if not row or row["status"] != "processing" or not str(row["lock_token"] or ""):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED payment retry lease persistence contract")
        conn.execute(
            "DELETE FROM payment_reconciliation_retry WHERE provider=? AND provider_payment_id=?",
            ("yookassa", payment_id),
        )


def _assert_ledgers(charge_id: str) -> None:
    with db() as conn:
        payment = conn.execute(
            "SELECT processing_status FROM payments WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
        refund = conn.execute(
            "SELECT status, attempts FROM telegram_stars_refunds WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
    if not payment or payment["processing_status"] != "side_effects_done":
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED payment ledger contract")
    if not refund or refund["status"] != "failed" or int(refund["attempts"]) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund ledger contract")


def _exercise_atomic_demo_schedule() -> None:
    from services.jobs import add_job, replace_demo_schedule

    # CI-only synthetic subject, far-future timestamps, no messenger effects.
    uid = -9_100_000_000 - (uuid.uuid4().int % 1_000_000_000)
    choices = [("2099-12-23T08:00:00+00:00", "2099-12-23T07:55:00+00:00", "work", "vk"),
               ("2099-12-23T09:00:00+00:00", "2099-12-23T08:55:00+00:00", "home", "max")]
    barrier = Barrier(2)

    def move(choice):
        send_at, reminder_at, kind, platform = choice
        barrier.wait(timeout=10)
        return replace_demo_schedule(uid, send_at, {"kind": kind, "platform": platform}, reminder_at_utc=reminder_at)

    def read_schedule():
        with db() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT job_type, run_at_utc, payload FROM jobs WHERE user_id=? AND done_at IS NULL ORDER BY job_type", (uid,)
            ).fetchall()]

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert all(pool.map(move, choices)), "both serialized demo selections must commit"
        prior = read_schedule()
        assert len(prior) == 2
        reminder, send = prior
        payload = json.loads(send["payload"])
        assert (send["run_at_utc"], reminder["run_at_utc"], payload["kind"], payload["platform"]) in choices
        assert payload == json.loads(reminder["payload"]), "reminder must use the exact same selected messenger"
        conflict = "2099-12-23T09:55:00+00:00"
        assert add_job(uid, "demo_reminder", conflict, {"kind": "work", "platform": "vk"})
        with db() as conn:
            conn.execute("UPDATE jobs SET done_at=? WHERE user_id=? AND run_at_utc=?", (conflict, uid, conflict))
        assert not replace_demo_schedule(uid, "2099-12-23T10:00:00+00:00", {"kind": "work", "platform": "vk"}, reminder_at_utc=conflict)
        assert read_schedule() == prior, "failed reminder must roll back both rows"
    finally:
        with db() as conn:
            conn.execute("DELETE FROM jobs WHERE user_id=? AND job_type IN ('demo_send','demo_reminder')", (uid,))


def _exercise_shared_demo_session_and_status() -> None:
    from services.jobs import claim_due_jobs, latest_demo_job_status, mark_done, replace_demo_schedule, reschedule
    from services.mood import get_or_create_demo_session, mark_audio_sent

    uid = 9_200_000_000 + (uuid.uuid4().int % 1_000_000_000)
    due, retry = "2099-12-24T11:00:00+00:00", "2099-12-24T11:01:00+00:00"
    try:
        # Distinct connections against actual PostgreSQL; no bot transport.
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(lambda _: get_or_create_demo_session(uid, kind="work", day="2099-12-24"), range(24)))
        assert len(set(ids)) == 1, "concurrent native/Telegram PRE must reuse one canonical session"
        assert get_or_create_demo_session(uid, kind="home", day="2099-12-24") != ids[0]
        mark_audio_sent(ids[0])
        assert get_or_create_demo_session(uid, kind="work", day="2099-12-24") != ids[0]
        assert replace_demo_schedule(uid, due, {"kind": "work", "platform": "max"})
        status = latest_demo_job_status(uid, now_utc="2099-12-24T10:59:00+00:00")
        assert status and status.state == "planned" and status.platform == "max"
        jobs = claim_due_jobs(due, demo_user_id=uid, demo_window=(due, "2099-12-24T11:02:00+00:00"))
        assert len(jobs) == 1
        assert reschedule(jobs[0], retry, last_error="fixture timeout")
        status = latest_demo_job_status(uid, now_utc=due)
        assert status and status.state == "retry" and status.scheduled_at_utc == due and status.next_attempt_at_utc == retry
        jobs = claim_due_jobs(retry, demo_user_id=uid, demo_window=(due, "2099-12-24T11:02:00+00:00"))
        assert len(jobs) == 1 and mark_done(jobs[0].id, jobs[0].lock_token)
        status = latest_demo_job_status(uid, now_utc=retry)
        assert status and status.state == "processed"
    finally:
        with db() as conn:
            conn.execute("DELETE FROM jobs WHERE user_id=?", (uid,))
            conn.execute("DELETE FROM idempotency WHERE user_id=?", (uid,))
            conn.execute("DELETE FROM mood_sessions WHERE user_id=?", (uid,))


def _exercise_candidate_demo_claim_scope() -> None:
    from services.jobs import add_job, claim_due_jobs, enqueue_post_prompt, mark_done, reschedule
    from services.mood import create_session, mark_audio_sent, set_pre

    # Fresh isolated CI database; no worker or messenger is called.
    uid = 9_100_000_000 + (uuid.uuid4().int % 1_000_000_000)
    other = uid + 1
    due = "2099-12-24T08:00:00+00:00"
    old_due = "2099-12-24T06:00:00+00:00"
    try:
        for actor, kind in ((uid, "demo_send"), (uid, "demo_reminder"), (uid, "funnel_offer"), (other, "demo_send")):
            assert add_job(actor, kind, due, {"kind": "work"})
        assert add_job(uid, "demo_send", old_due, {"kind": "home"})
        sid = create_session(uid, kind="work", source="demo", day="2099-12-24")
        set_pre(sid, 0)
        mark_audio_sent(sid)
        paid = create_session(uid, kind="home", source="auto", day="2099-12-24")
        set_pre(paid, 0)
        mark_audio_sent(paid)
        assert add_job(uid, "post_prompt", due, {"session_id": str(paid)})
        barrier = Barrier(2)
        def enqueue(_):
            barrier.wait(timeout=10)
            return enqueue_post_prompt(uid, sid, due)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(enqueue, range(2)))
        assert sum(results) == 1
        claimed = claim_due_jobs(due, demo_user_id=uid, demo_window=("2099-12-24T07:00:00+00:00", "2099-12-24T09:00:00+00:00"))
        assert {(job.user_id, job.job_type) for job in claimed} == {(uid, "demo_send"), (uid, "demo_reminder"), (uid, "post_prompt")}
        post = next(job for job in claimed if job.job_type == "post_prompt")
        assert json.loads(post.payload)["session_id"] == str(sid)
        assert not enqueue_post_prompt(uid, sid, due)  # a repeat cannot remove the in-flight delivery
        retry = "2099-12-24T08:01:00+00:00"
        assert reschedule(post, retry, last_error="synthetic timeout")
        assert not enqueue_post_prompt(uid, sid, retry)
        with db() as conn:
            rows = conn.execute("SELECT user_id, job_type, run_at_utc, locked_at,payload FROM jobs WHERE user_id IN (?,?)", (uid, other)).fetchall()
        assert len(rows) == 7
        assert all(bool(row["locked_at"]) == (row["user_id"] == uid and row["run_at_utc"] == due and row["job_type"] in {"demo_send", "demo_reminder"}) for row in rows)
        retried = claim_due_jobs(retry, demo_user_id=uid, demo_window=(due, "2099-12-24T09:00:00+00:00"))
        assert len(retried) == 1 and retried[0].id == post.id and mark_done(retried[0].id,retried[0].lock_token)
        print("POSTGRES_CI_ATOMIC_DEMO_POST_PROMPT_OK")
    finally:
        with db() as conn:
            conn.execute("DELETE FROM jobs WHERE user_id IN (?,?)", (uid, other))
            conn.execute("DELETE FROM idempotency WHERE user_id IN (?,?)", (uid, other))
            conn.execute("DELETE FROM mood_sessions WHERE user_id IN (?,?)", (uid, other))


def _exercise_concurrent_media_cache_rejection() -> None:
    from tempfile import TemporaryDirectory
    from services.messenger.media_assets import get_cached_media_token, invalidate_media_token, store_media_token

    # Real PostgreSQL, synthetic token/file; no network or production data.
    with TemporaryDirectory(prefix="metro-media-smoke-") as temporary:
        path = Path(temporary) / "fixture.ogg"
        path.write_bytes(b"synthetic")
        for platform in ("vk", "max"):
            try:
                store_media_token(platform, path, "old-token", media_type="audio")
                assert invalidate_media_token(platform, path, media_type="audio", expected_remote_token="old-token")
                store_media_token(platform, path, "new-token", media_type="audio")
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda _: invalidate_media_token(platform, path, media_type="audio", expected_remote_token="old-token"), range(2)))
                assert results == [False, False]
                cached = get_cached_media_token(platform, path, media_type="audio")
                assert cached is not None and cached.remote_token == "new-token"
            finally:
                invalidate_media_token(platform, path, media_type="audio")


def _exercise_yookassa_checkout_quote() -> None:
    suffix = uuid.uuid4().hex
    user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
    package = package_by_id("practice_start_7")
    # Deliberately differs from the old static catalog price.
    quote = CheckoutQuote(suffix, user_id, package.package_id, (package.price_rub + 20) * 100, "RUB", "max", "")
    bar = Barrier(2)

    def reserve(candidate: CheckoutQuote) -> bool:
        bar.wait(timeout=10)
        return reserve_checkout_quote(candidate)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reserve, quote)
        second = pool.submit(reserve, replace(quote, amount_minor=quote.amount_minor + 100))
        won, other_won = first.result(timeout=15), second.result(timeout=15)
    if won == other_won:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED checkout id reserved with incompatible prices")
    if other_won:
        quote = replace(quote, amount_minor=quote.amount_minor + 100)
    provider_obj = {
        "id": f"postgres-ci-yookassa-{suffix}",
        "status": "succeeded",
        "amount": {"currency": "RUB", "value": f"{quote.amount_minor // 100}.00"},
        "metadata": {
            "quote_version": QUOTE_VERSION, "intent_id": quote.intent_id, "kind": "tokens",
            "user_id": str(user_id), "external_user_id": str(user_id),
            "package_id": quote.package_id, "source": quote.source,
        },
    }
    if not bind_checkout_payment(quote, provider_obj):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED checkout binding")
    event = {"event": "payment.succeeded", "object": provider_obj}
    before_money = _growth_money()
    if not all(record_yookassa_webhook(event).side_effects_done for _ in range(2)):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED quoted payment did not reconcile")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED quoted payment not credited exactly once")
    after_money = _growth_money()
    if (after_money["revenue_minor"] - before_money["revenue_minor"] != quote.amount_minor
            or after_money["stars_units"] != before_money["stars_units"]
            or after_money["payments"] - before_money["payments"] != 1
            or after_money["fulfillment_review_count"] != before_money["fulfillment_review_count"]):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED Growth YooKassa denomination/fulfillment evidence")
    print("POSTGRES_CI_GROWTH_YOOKASSA_EVIDENCE_OK")
    print("POSTGRES_CI_YOOKASSA_CHECKOUT_QUOTE_OK")


def _exercise_concurrent_catalog_edit() -> None:
    if telegram_stars_pricing_mode() != "explicit":
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED explicit Stars required for catalog edit scenario")
    sku = "practice_start_7"
    before = current_price(sku)
    gate = Barrier(2)

    def save(offset: int) -> bool:
        gate.wait(timeout=10)
        return change_price(sku, expected=before, rub=before.rub + offset, xtr=before.xtr, changed_by=8_000_000_001)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, (17, 18)))
    after = current_price(sku)
    if sum(results) != 1 or after.revision != before.revision + 1 or after.rub not in {before.rub + 17, before.rub + 18}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent catalog edit")
    if not change_price(sku, expected=after, rub=before.rub, xtr=before.xtr, changed_by=8_000_000_001):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED catalog reset for second CI run")
    print("POSTGRES_CI_CATALOG_COMPARE_AND_SET_OK")


def _exercise_direct_campaign_measurement() -> None:
    from unittest.mock import patch
    from services.admin_ad_links import direct_campaign_link
    from services.growth_autopilot import _verified_acquisition_snapshot
    from services.growth_click_tracking import issue_measurement_ticket, redeem_measurement_ticket
    from services.events import log_runtime_event
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once

    account = f"ci-{uuid.uuid4().hex}"
    campaign_id = 765
    ready = Barrier(2)

    def bind(_):
        ready.wait(timeout=10)
        return direct_campaign_link(account, campaign_id, create=True)

    with patch.dict(os.environ, {"GROWTH_CLICK_BASE_URL": "https://metrotherapy.ru"}):
        with ThreadPoolExecutor(max_workers=2) as pool:
            links = list(pool.map(bind, range(2)))
        link, duplicate = links
        if not link or link != duplicate:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED duplicate Direct campaign binding")
        foreign = direct_campaign_link(account+"-other", campaign_id, create=True)
        if not foreign or foreign["payload"] == link["payload"]:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED foreign Direct campaign binding")
        ticket = issue_measurement_ticket(link["payload"], platform="vk")
        user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
        if not ticket or not redeem_measurement_ticket(user_id, platform="vk", token=ticket):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED consented Direct entry")
        if not issue_measurement_ticket(foreign["payload"], platform="vk"):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED foreign receipt fixture")
        log_runtime_event(user_id, event_type="sub_menu_open", source="vk", payload={})
        pending = _verified_acquisition_snapshot("all", link=link)
        unrelated = _verified_acquisition_snapshot("all", link=foreign)
        if pending["complete"] or pending["bridge_pending_choices"] != 1 or not unrelated["complete"]:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED pending Direct receipt must not present zero")
        if run_event_conversion_bridge_once(batch_size=500).error:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED canonical engagement bridge")
        cohort = _verified_acquisition_snapshot("all", link=link)
        if not cohort["complete"] or (cohort["choices"], cohort["starts"], cohort["tariff_open"], cohort["paid"]) != (1, 1, 1, 0):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED exact Direct receipt cohort")
        # Sequence order and visibility order differ: keep the lower event
        # uncommitted while a later ID commits and is processed.
        def publish_ahead():
            with db() as visible:
                log_runtime_event(user_id+1, event_type="sub_menu_open", source="vk", payload={}, conn=visible, strict=True)
            return run_event_conversion_bridge_once(batch_size=500)

        with db() as hidden:
            log_runtime_event(user_id, event_type="audio_listened", source="vk",
                              payload={"sequence_key":"demo", "source":"manual_confirmed"}, conn=hidden, strict=True)
            # The production DB adapter may reuse a connection per thread.
            # A different thread guarantees genuinely independent transactions.
            with ThreadPoolExecutor(max_workers=1) as pool:
                ahead = pool.submit(publish_ahead).result(timeout=15)
            if ahead.error or not ahead.inserted:
                raise SystemExit("POSTGRES_CI_SMOKE_FAILED later event could not commit while earlier event is hidden")
        pending = _verified_acquisition_snapshot("all", link=link)
        if pending["complete"] or pending["bridge_pending_choices"] != 1:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED lower ID committed after cursor must remain pending")
        recovered = run_event_conversion_bridge_once(batch_size=500)
        complete = _verified_acquisition_snapshot("all", link=link)
        if recovered.inserted != 1 or recovered.last_event_id != ahead.last_event_id or not complete["complete"] or complete["demo_ack"] != 1:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED lower committed event must project exactly once without retreating cursor")
        # Compare the same choice at a fixed age; a late conversion must not
        # outperform a newer cohort merely by having longer follow-up.
        from datetime import datetime, timedelta, timezone
        from services.growth_creative_diagnostics import format_local_creative_review

        old = datetime.now(timezone.utc).replace(microsecond=0)-timedelta(days=10)
        with db() as conn:
            receipt = conn.execute("SELECT correlation_id FROM events WHERE user_id=? AND name='funnel_start_command'", (user_id,)).fetchone()[0]
            conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='messenger_choice'", (old.isoformat(), receipt))
            conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='funnel_start_command'",
                         ((old+timedelta(minutes=1)).isoformat(), receipt))
            conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='sub_menu_open'",
                         ((old+timedelta(hours=24)).isoformat(), user_id))
            conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='audio_listened'",
                         ((old+timedelta(hours=25)).isoformat(), user_id))
            before = [tuple(row) for row in conn.execute(
                "SELECT id,measurement_receipt,created_at,status,dispatch_allowed FROM growth_conversion_outbox "
                "WHERE measurement_receipt=? ORDER BY id", (receipt,)).fetchall()]
        day = _verified_acquisition_snapshot("all", link=link, horizon_hours=24)
        week = _verified_acquisition_snapshot("all", link=link, horizon_hours=168)
        if not day["complete"] or not week["complete"] or len(day["items"]) != 1 or len(week["items"]) != 1:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED fixed-horizon evidence")
        if tuple(day["items"][0][k] for k in ("mature_choices", "mature_starts", "mature_tariff_open", "mature_demo_ack")) != (1,1,1,0):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED 24h inclusive boundary")
        if week["items"][0]["mature_demo_ack"] != 1:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED 7d late engagement")
        cutoff = old+timedelta(days=11)
        dated = _verified_acquisition_snapshot("month", link=link, horizon_hours=24, as_of_utc=cutoff)
        assert dated["complete"] and dated["items"][0]["mature_choices"] == 1
        assert dated["period_start_utc"] == (cutoff-timedelta(days=30)).isoformat()
        assert dated["observed_through_utc"] == cutoff.isoformat()
        report, _ = format_local_creative_review(day, period="all", page=0)
        if "Равное окно первых 24 ч" not in report or receipt in report:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED fixed-horizon privacy")
        with db() as conn:
            after = [tuple(row) for row in conn.execute(
                "SELECT id,measurement_receipt,created_at,status,dispatch_allowed FROM growth_conversion_outbox "
                "WHERE measurement_receipt=? ORDER BY id", (receipt,)).fetchall()]
        if after != before:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED fixed-horizon report changed original receipts")
        print("POSTGRES_CI_FIXED_WINDOW_OK")
        # A registered quote plus an outbox claim is not money; only the real
        # canonical reconciliation/grant can establish the chooser outcome.
        from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
        from services.payments import verified_reconciliation
        from services.growth_click_tracking import withdraw_local_measurement

        quote = CheckoutQuote("pg-chooser-"+uuid.uuid4().hex, user_id, "practice_start_7", 12300, "RUB", "vk", "")
        assert reserve_checkout_quote(quote)
        provider = {"id": "pg-chooser-"+uuid.uuid4().hex, "status": "succeeded", "paid": True,
                    "amount": {"value": "123.00", "currency": "RUB"},
                    "metadata": {"quote_version": QUOTE_VERSION, "intent_id": quote.intent_id, "kind": "tokens",
                                 "user_id": str(user_id), "external_user_id": str(user_id),
                                 "package_id": quote.package_id, "source": "vk"}}
        assert bind_checkout_payment(quote, provider)
        with db() as conn:
            conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                         ((old+timedelta(hours=2)).isoformat(), quote.intent_id))
        fake = record_payment_conversion_dry_run_safe(source_platform="yookassa", source_event="payment.succeeded",
            external_event_id=provider["id"], user_id=user_id, amount_minor=12300, currency="RUB")
        assert fake.inserted
        summary = _verified_acquisition_snapshot("all", link=link)
        assert not summary["complete"] and summary["paid"] == 0
        with db() as conn:
            conn.execute("DELETE FROM growth_conversion_outbox WHERE id=?", (fake.row_id,))
        with patch.object(verified_reconciliation, "verify_yookassa_webhook_with_provider", return_value=provider):
            for _ in range(2):
                result = verified_reconciliation.record_verified_yookassa_webhook({"event": "payment.succeeded", "object": provider})
                assert result.ok and result.side_effects_done and result.processing_status == "side_effects_done"
        summary = _verified_acquisition_snapshot("all", link=link)
        assert summary["complete"] and summary["paid"] == summary["paid_yookassa"] == 1
        withdraw_local_measurement(user_id, platform="vk")
        summary = _verified_acquisition_snapshot("all", link=link)
        assert summary["complete"] and summary["paid"] == 0 and summary["withdrawn"] == 1
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM payments WHERE provider_charge_id=? AND processing_status='side_effects_done'",
                                (provider["id"],)).fetchone()[0] == 1
        print("POSTGRES_CI_CHOOSER_CANONICAL_PAYMENT_OK")
        # Exact registered links with duplicate labels and a choice with no
        # start: stale registration cannot manufacture a denominator.
        from services.admin_ad_links import create_ad_link
        label = "pg-chooser-"+uuid.uuid4().hex
        first = create_ad_link("yandex_direct", campaign=label, creative="one")
        second = create_ad_link("yandex_direct", campaign=label, creative="one")
        assert issue_measurement_ticket(first["payload"], platform="vk")
        assert issue_measurement_ticket(second["payload"], platform="vk")
        with db() as conn:
            conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND meta LIKE ?",
                         (old.isoformat(), "%"+label+"%"))
        exact = _verified_acquisition_snapshot("all", horizon_hours=24)
        candidates = [row for row in exact["items"] if row["campaign"] == label]
        assert {row["registered_link_id"] for row in candidates} == {str(first["id"]), str(second["id"])}
        assert all(row["mature_choices"] == 1 and row["mature_starts"] == 0 for row in candidates)
        with db() as conn:
            conn.execute("UPDATE admin_ad_links SET creative='replaced' WHERE id=?", (first["id"],))
        assert not _verified_acquisition_snapshot("all", link=first, horizon_hours=24)["complete"]
        with db() as conn:
            conn.execute("UPDATE admin_ad_links SET creative='one' WHERE id=?", (first["id"],))
        assert _verified_acquisition_snapshot("all", link=first, horizon_hours=24)["complete"]
        print("POSTGRES_CI_CHOOSER_EXACT_LINK_OK")
    print("POSTGRES_CI_DIRECT_MEASUREMENT_OK")


def _exercise_exclusive_candidate_actor_scope() -> None:
    import psycopg

    from scripts.check_candidate_isolation import IsolationError
    from scripts.prepare_exclusive_candidate import OwnerVKReplayApproval, read_actor_scope
    import hashlib
    import json

    # Temporary tables shadow the real schema only on this CI connection.
    # No account or event from the smoke DB is changed or considered.
    with psycopg.connect(CONFIG.database_url, autocommit=True) as conn:
        cur = conn.cursor()
        cur.execute("CREATE TEMP TABLE accounts(account_id bigint, primary_user_id bigint, status text)")
        cur.execute("CREATE TEMP TABLE account_channel_identities(account_id bigint, platform text, external_user_id text, verified_at text)")
        cur.execute("CREATE TEMP TABLE events(id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,user_id bigint NOT NULL, name text, source text, created_at text,event_type text,payload text,meta text)")
        cur.execute("INSERT INTO accounts VALUES (1,101,'active')")
        cur.execute("INSERT INTO account_channel_identities VALUES (1,'telegram','11','verified'),(1,'vk','12','verified'),(1,'max','13','verified')")
        recent, cutoff, old = '2026-01-02T12:00:00', '2026-01-02T00:00:00', '2026-01-01T00:00:00'
        event = 'messenger_payload_normalized'
        cur.executemany("INSERT INTO events(user_id,name,source,created_at) VALUES (%s,%s,%s,%s)", [
            (11, event, 'telegram', recent), (12, event, 'vk', recent), (13, event, 'max', recent),
            (101, 'messenger_action_completed', 'vk', recent), (999, event, 'vk', old),
        ])
        assert read_actor_scope(cur, [101], cutoff) == {'telegram':['11'], 'vk':['12'], 'max':['13']}
        # Never mistake raw numeric collisions, an unlinked second VK user,
        # or a canonical foreign account for the verified administrator.
        for actor, name, platform in [(999,event,'vk'), (101,event,'vk'), (11,event,'vk'),
                                      (13,event,None), (12,'messenger_action_completed','vk')]:
            with conn.transaction():
                cur.execute("INSERT INTO events(user_id,name,source,created_at) VALUES (%s,%s,%s,%s)", (actor,name,platform,recent))
                try:
                    read_actor_scope(cur,[101],cutoff)
                except IsolationError as exc:
                    assert 'another account' in str(exc)
                else:
                    raise AssertionError('foreign or ambiguous activity admitted')
                cur.execute("DELETE FROM events WHERE user_id=%s AND name=%s AND source IS NOT DISTINCT FROM %s AND created_at=%s", (actor,name,platform,recent))
        assert read_actor_scope(cur,[101],cutoff)['vk'] == ['12']
        record = {"action":"message_new", "changed":False, "event_key_hash":"a"*16, "normalized_len":5, "raw_len":5}
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        historic = []
        for _ in range(3):
            cur.execute("INSERT INTO events(user_id,name,source,created_at,event_type,payload,meta) VALUES (99,%s,'vk',%s,%s,%s,%s) RETURNING id",
                        (event,recent,event,canonical,canonical))
            historic.append(cur.fetchone()[0])
        approval = OwnerVKReplayApproval(99,tuple(historic),"a"*16,hashlib.sha256(canonical.encode()).hexdigest())
        assert read_actor_scope(cur,[101],cutoff,approval)['vk'] == ['12']
        # A new replay is not covered even if its payload is identical;
        # real activity and numeric cross-channel collisions remain blocked.
        for actor, name, platform in [(99,event,'vk'), (99,'messenger_action_completed','vk'),
                                      (99,event,'max'), (999,event,'vk')]:
            with conn.transaction():
                cur.execute("INSERT INTO events(user_id,name,source,created_at,event_type,payload,meta) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                            (actor,name,platform,recent,name,canonical,canonical))
                row_id = cur.fetchone()[0]
                try:
                    read_actor_scope(cur,[101],cutoff,approval)
                except IsolationError:
                    pass
                else:
                    raise AssertionError('unapproved activity admitted')
                cur.execute("DELETE FROM events WHERE id=%s",(row_id,))
        cur.execute("UPDATE events SET meta='{}' WHERE id=%s",(historic[0],))
        try:
            read_actor_scope(cur,[101],cutoff,approval)
        except IsolationError:
            pass
        else:
            raise AssertionError('modified replay admitted')
    print("POSTGRES_CI_EXCLUSIVE_ACTOR_SCOPE_OK")

def _exercise_public_package_sales_report() -> None:
    from services.admin_tariffs import build_public_package_sales_report
    from services.payments.yookassa_refunds import record_yookassa_refund
    from services.roles import grant_role, revoke_role

    suffix = uuid.uuid4().hex
    user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
    admin = user_id + 1
    sku = "practice_60"
    initial = current_price(sku)
    grant_role(admin, "admin")
    old_payload = build_stars_payload(buyer_user_id=user_id, package_id=sku)
    quote = CheckoutQuote("report-"+suffix, user_id, sku, initial.rub*100, "RUB", "max", "")
    payment_id = "report-payment-"+suffix
    obj = {"id": payment_id, "status": "succeeded", "amount":{"currency":"RUB", "value":f"{initial.rub}.00"},
           "metadata":{"quote_version":QUOTE_VERSION, "intent_id":quote.intent_id, "kind":"tokens", "package_id":sku,
                       "user_id":str(user_id), "external_user_id":str(user_id), "source":"max"}}
    if not reserve_checkout_quote(quote) or not bind_checkout_payment(quote, obj):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED package report invoice binding")
    if not change_price(sku, expected=initial, rub=initial.rub+19, xtr=initial.xtr+5, changed_by=admin):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED package report catalog edit")
    event = {"event":"payment.succeeded", "object":obj}
    if not all(record_yookassa_webhook(event).side_effects_done for _ in range(2)):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED package report quote settlement")
    stars_id = "report-stars-"+suffix
    for _ in range(2):
        result = record_successful_stars_payment(user_id=user_id, payload=old_payload, total_amount=initial.xtr,
                                                currency="XTR", telegram_charge_id=stars_id)
        if not result.completed:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED package report Stars settlement")
    report = build_public_package_sales_report(sku, days=30, staff_id=admin)
    if (f"RUB: 1 выполненных покупок · {initial.rub}.00 ₽" not in report
            or f"XTR: 1 выполненных покупок · {initial.xtr} Stars" not in report
            or report.count("по текущей цене 0") != 2 or suffix in report or str(user_id) in report):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED public package report historical prices or privacy")
    refund = record_yookassa_refund({"event":"refund.succeeded", "object":{
        "id":"report-refund-"+suffix, "status":"succeeded", "payment_id":payment_id,
        "amount":{"currency":"RUB", "value":f"{initial.rub}.00"}}})
    if refund.processing_status != "refunded":
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED package report refund")
    report = build_public_package_sales_report(sku, days=30, staff_id=admin)
    if "RUB: 0 выполненных покупок" not in report or "возврат или сверка возврата 1" not in report:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refunded payment remained in package report")
    revoke_role(admin, "admin")
    try:
        build_public_package_sales_report(sku, days=30, staff_id=admin)
    except PermissionError:
        pass
    else:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED package report stale role")
    print("POSTGRES_CI_PUBLIC_PACKAGE_SALES_OK")


def _exercise_direct_configuration_review() -> None:
    """Complete canonical moderation receipt + current readback on real PostgreSQL.

    This is a provider-contract fixture, never a request to an actual cabinet.
    """
    from services.migrations.postgres_growth_identity_width_v1 import GROWTH_REFERENCES
    with db() as conn:
        names = {row["indexname"] for row in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname=current_schema()").fetchall()}
        assert {"idx_growth_apply_verified_target", "idx_growth_apply_audit_request_event"} <= names
        for table, columns in GROWTH_REFERENCES.items():
            rows = conn.execute("SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?", (table,)).fetchall()
            types = {row["column_name"]: row["data_type"] for row in rows}
            assert all(types.get(column) == "bigint" for column in columns)

    from copy import deepcopy
    from types import SimpleNamespace
    from services import growth_apply_gateway as gateway, growth_apply_review as review
    from services import growth_yandex_campaigns as direct
    from services.growth_autopilot import build_provider_configuration_review

    account = f"ci-{uuid.uuid4().hex}"
    actor = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
    reviewer = actor + 1
    cid = 765
    landing = "https://metrotherapy.ru/listen"
    campaign = {"Id": cid, "Type": "UNIFIED_CAMPAIGN", "Currency": "RUB", "State": "OFF", "Status": "DRAFT",
                "StatusPayment": "ALLOWED", "TimeZone": "Europe/Moscow", "UnifiedCampaign": {**direct.YandexCampaigns._bidding_strategy(50000),
                "PackageBiddingStrategy": None, "WeeklyBudgetRollover": 0}}
    group = {"Id": 25, "CampaignId": cid, "Type": "UNIFIED_AD_GROUP", "RegionIds": [47],
             "UnifiedAdGroup": {"OfferRetargeting": "NO"}}
    manual = {"Id": 56, "CampaignId": cid, "AdGroupId": 25, "Keyword": "аудио для отдыха",
              "Status": "DRAFT", "State": "ON", "Bid": 25_000_000}
    auto = {**manual, "Id": 57, "Keyword": "---autotargeting", "AutotargetingSettings": direct.precise_search_settings(),
            "AutotargetingSearchBidIsAuto": "NO"}
    ad = {"Id": 27, "CampaignId": cid, "AdGroupId": 25, "Type": "RESPONSIVE_AD", "State": "OFF", "Status": "DRAFT",
          "ResponsiveAd": {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
                           "Href": landing, "AdImages": None, "VideoExtensions": None}}
    env = {"GROWTH_AD_EXECUTION_ENABLED": "true", "GROWTH_APPLY_ALLOW_PAUSE_RESUME": "true",
           "GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH": "true", "GROWTH_APPLY_KILL_SWITCH": "false",
           "GROWTH_YANDEX_CAMPAIGN_IDS": str(cid), "GROWTH_YANDEX_CLIENT_LOGIN": account,
           "GROWTH_YANDEX_TOKEN": "isolated-ci-no-provider", "GROWTH_YANDEX_TOKEN_EXPIRES_AT": "2099-01-01T00:00:00+00:00",
        "GROWTH_YANDEX_TOKEN_SCOPE": "direct:api",
           "GROWTH_YANDEX_MAX_WEEKLY_MINOR": "100000",
           "GROWTH_YANDEX_MONTHLY_MONITOR_MINOR": "10000000", "GROWTH_YANDEX_LANDING_URL": landing}
    # Explicit, current synthetic policy only for the patched local provider.
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    env.update({
        "GROWTH_MONTHLY_BUDGET_MINOR": "10000000", "GROWTH_DAILY_BUDGET_MINOR": "1000000",
        "GROWTH_VK_ADS_ENABLED": "0", "GROWTH_VK_ADS_WRITES_ENABLED": "0",
        "GROWTH_VK_ADS_ACCESS_TOKEN": "", "GROWTH_VK_ADS_ACCOUNT_ID": "",
        "VISUAL_CREATIVE_ENABLED": "0", "VISUAL_GATEWAY_URL": "", "VISUAL_GATEWAY_TOKEN": "",
        "GROWTH_TELEGRAM_ADS_ENABLED": "0", "GROWTH_TELEGRAM_ADS_WRITES_ENABLED": "0",
        "GROWTH_AD_COMPLIANCE_POLICY_JSON": json.dumps([{
            "provider": "yandex_direct", "placement": "yandex_search", "account": account,
            "advertiser_country": "RU", "target_country": "RU", "policy_verified": True,
            "verified_on": today.isoformat(), "valid_until": (today + timedelta(days=1)).isoformat(),
            "evidence_reference": "isolated CI synthetic policy review", "territory_scope_verified": True,
            "allowed_region_ids": [47],
        }]),
    })
    methods: list[str] = []
    audit = False

    def provider(url: str, *, json: dict[str, Any], **kwargs: Any) -> Any:
        assert kwargs["headers"]["Client-Login"] == account and kwargs["allow_redirects"] is False
        if url.endswith("/reports"):
            assert not audit
            return SimpleNamespace(status_code=200, content=b"CampaignId\tImpressions\tClicks\tCost\n765\t0\t0\t0.00\n")
        method = json["method"]
        methods.append(method)
        assert not audit or method == "get"
        if url.endswith("/campaigns"):
            result = {"Campaigns": [campaign]}
        elif url.endswith("/adgroups"):
            result = {"AdGroups": [group]}
        elif url.endswith("/keywords"):
            result = {"Keywords": [manual, auto]}
        elif url.endswith("/audiencetargets"):
            result = {"AudienceTargets": []}
        elif url.endswith("/ads") and method == "moderate":
            assert json["params"]["SelectionCriteria"]["Ids"] == [27]
            ad["Status"] = "MODERATION"
            result = {"ModerateResults": [{"Id": 27}]}
        else:
            assert url.endswith("/ads") and method == "get"
            result = {"Ads": [ad]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": deepcopy(result)})

    with (patch.dict(os.environ, env), patch.object(direct.requests, "post", provider),
          patch("services.admin.is_superadmin", side_effect=lambda uid: uid == actor),
          patch.object(review, "is_superadmin", side_effect=lambda uid: uid == reviewer)):
        row = gateway.create_campaign_change(action="campaign_launch", campaign_id=cid, actor=actor, ad_id=27,
                                             weekly_budget_minor=50000, previous_weekly_minor=50000)
        token = review.prepare_review_confirmation(request_id=row["id"], decision="approve", admin_id=reviewer)["token"]
        barrier = Barrier(2)

        def confirm(_: int) -> bool:
            barrier.wait(timeout=10)
            try:
                return review.consume_review_confirmation(token=token, admin_id=reviewer)["request"]["status"] == "approved"
            except (ValueError, RuntimeError) as exc:
                if str(exc) not in {"review_confirmation_not_pending", "review_confirmation_concurrent_consume"}:
                    raise
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            decisions = list(pool.map(confirm, range(2)))
        if sum(decisions) != 1:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED exactly-once configuration review approval")
        execution_result = gateway.execute_campaign_change(request_id=row["id"], actor=actor)
        if execution_result["status"] != "verified" or methods.count("moderate") != 1:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED configuration review execution receipt: " + str(execution_result.get("status")) + ": " + str(execution_result.get("reason") or "")[:200])
        with db() as conn:
            request = conn.execute("SELECT requested_by,decided_by FROM growth_apply_requests WHERE id=?", (row["id"],)).fetchone()
            audit_rows = conn.execute("SELECT actor_id FROM growth_apply_audit WHERE request_id=?", (row["id"],)).fetchall()
            execution = conn.execute("SELECT executor_id,evidence_json FROM growth_apply_executions WHERE request_id=?", (row["id"],)).fetchone()
            confirmation = conn.execute("SELECT admin_id FROM growth_apply_confirmations WHERE request_id=?", (row["id"],)).fetchone()
            assert request["requested_by"] == actor and request["decided_by"] == reviewer
            assert {actor, reviewer} <= {r["actor_id"] for r in audit_rows}
            assert execution["executor_id"] == actor and confirmation["admin_id"] == reviewer
            budget_receipt = conn.execute("SELECT scope,day_required_minor FROM growth_budget_reservations WHERE request_id=?", (row["id"],)).fetchone()
            assert budget_receipt is not None and budget_receipt["scope"] == "global" and budget_receipt["day_required_minor"] == 61000
        audit = True
        methods.clear()
        campaign["Status"] = "MODERATION"
        page, cursor = gateway.moderation_history_page(staff_id=actor, campaign_id=cid)
        assert cursor is None and len(page) == 1 and page[0]["initial"] == "MODERATION" and page[0]["last"] is None
        assert not methods
        first = gateway.observe_reviewed_moderation(staff_id=actor, request_id=row["id"])
        assert first["moderation"] == "MODERATION" and methods == ["get"] * 10
        campaign["Status"] = ad["Status"] = "REJECTED"
        second = gateway.observe_reviewed_moderation(staff_id=actor, request_id=row["id"])
        assert second["moderation"] == "REJECTED" and methods == ["get"] * 20
        for item in (campaign, ad, manual, auto):
            item["Status"] = "ACCEPTED"
        campaign["State"] = ad["State"] = "ON"
        third = gateway.observe_reviewed_moderation(staff_id=actor, request_id=row["id"])
        assert third["moderation"] == "ACCEPTED" and methods == ["get"] * 30
        page, cursor = gateway.moderation_history_page(staff_id=actor, campaign_id=cid)
        assert cursor is None and page[0]["initial"] == "MODERATION" and page[0]["last"]["moderation"] == "ACCEPTED"
        with db() as conn:
            preserved = conn.execute("SELECT evidence_json FROM growth_apply_executions WHERE request_id=?", (row["id"],)).fetchone()
            observations = conn.execute("SELECT details_json,actor_id FROM growth_apply_audit WHERE request_id=? AND event_type='moderation_observed' ORDER BY id", (row["id"],)).fetchall()
            assert preserved["evidence_json"] == execution["evidence_json"]
            assert [json.loads(item["details_json"])["moderation"] for item in observations] == ["MODERATION", "REJECTED", "ACCEPTED"]
            assert all(item["actor_id"] == actor for item in observations)
        print("POSTGRES_CI_MODERATION_FOLLOWUP_OK")
        methods.clear()
        observed = build_provider_configuration_review(staff_id=actor, campaign_id=cid)
        if "совпали с сохранённой заявкой" not in observed or "аудио для отдыха" not in observed or account in observed:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED configuration matching or privacy")
        auto["AutotargetingSettings"]["Categories"]["Broader"] = "YES"
        observed = build_provider_configuration_review(staff_id=actor, campaign_id=cid)
        if "Отличается от сохранённой заявки: автотаргетинг/сегменты" not in observed or "широкие" not in observed:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED configuration drift")
        assert methods == ["get"] * 20
        assert gateway.reviewed_moderation_rows(account, cid) is not None
        assert len(gateway.reviewed_moderation_rows(account, cid) or []) == 1
        assert not gateway.reviewed_moderation_rows(account + "-foreign", cid)
        try:
            build_provider_configuration_review(staff_id=actor+2, campaign_id=cid)
        except PermissionError:
            pass
        else:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED configuration read permission")
        assert methods == ["get"] * 20
    # This account is a random, synthetic fixture. Reuse-mode CI repeats the
    # smoke in the same DB; remove only its staged readout, not any real data or
    # the immutable admission receipt. Production never auto-adopts a new account.
    from services.growth_budget_reservations import account_digest
    with db() as conn:
        conn.execute("DELETE FROM growth_budget_weekly_observation WHERE id=1 AND account_digest=?",
                     (account_digest(account),))
    print("POSTGRES_CI_DIRECT_CONFIGURATION_REVIEW_OK")




def _exercise_conversion_hub_canonical_money() -> None:
    from services.growth_conversion_hub import conversion_hub_snapshot, enqueue_conversion_dry_run
    from services.payments.yookassa_refunds import record_yookassa_refund

    before = conversion_hub_snapshot("all")
    actor = 8_000_000_000+uuid.uuid4().int % 1_000_000_000
    phantom = enqueue_conversion_dry_run(conversion_type="payment_success", source_platform="yookassa",
        source_event="payment.succeeded", external_event_id="pg-hub-phantom-"+uuid.uuid4().hex,
        user_id=actor, amount_minor=12300)
    assert phantom.inserted
    after = conversion_hub_snapshot("all")
    assert after["counts"].get("payment_success", 0) == before["counts"].get("payment_success", 0)+1
    assert after["canonical_fulfilled"] == before["canonical_fulfilled"]
    amount = f"{current_price('practice_start_7').rub}.00"
    payment_id = "pg-hub-real-"+uuid.uuid4().hex
    payload = {"event":"payment.succeeded","object":{"id":payment_id,"status":"succeeded",
               "amount":{"value":amount,"currency":"RUB"},"metadata":{"project":"metrotherapy","kind":"tokens",
               "user_id":str(actor),"external_user_id":str(actor),"source":"telegram","package_id":"practice_start_7"}}}
    result = record_yookassa_webhook(payload)
    assert result.side_effects_done
    actual = conversion_hub_snapshot("all")
    rub_before = before["canonical_fulfilled"]["providers"]["yookassa"]
    rub_after = actual["canonical_fulfilled"]["providers"]["yookassa"]
    assert rub_after["products"] == rub_before["products"]+1
    assert actual["counts"] == after["counts"]
    refund = {"event":"refund.succeeded","object":{"id":"pg-hub-refund-"+uuid.uuid4().hex,"status":"succeeded",
              "payment_id":payment_id,"amount":{"value":amount,"currency":"RUB"}}}
    assert record_yookassa_refund(refund).processing_status == "refunded"
    final = conversion_hub_snapshot("all")["canonical_fulfilled"]["providers"]["yookassa"]
    assert final["products"] == rub_after["products"] and final["fully_refunded"] == rub_after["fully_refunded"]+1
    print("POSTGRES_CI_CONVERSION_HUB_CANONICAL_MONEY_OK")


def _exercise_native_direct_measurement() -> None:
    """A native opt-in has no fictional website click or chooser on PG."""
    import re
    from services.admin_ad_links import create_ad_link
    from services.events import log_runtime_event
    from services.funnel_analytics import direct_entry_breakdown
    from services.growth_click_tracking import handle_direct_measurement_entry
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    from services.messenger.entrypoints import register_user_entry

    campaign = "pg-native-" + uuid.uuid4().hex[:12]
    link = create_ad_link("organic", campaign=campaign, creative="native")
    accounts = []
    for offset, channel in enumerate(("telegram", "vk", "max")):
        external = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000 + offset
        uid = int(register_user_entry(external, platform=channel, external_user_id=str(external)).user_id)
        prompt = handle_direct_measurement_entry(uid, platform=channel, payload="acq_" + link["payload"])
        match = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", prompt or "")
        if not match:
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED native direct consent prompt")
        token = match.group(1)
        if "включён" not in (handle_direct_measurement_entry(uid, platform=channel, payload=token) or ""):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED native direct consent receipt")
        log_runtime_event(uid, event_type="sub_menu_open", source=channel, payload={})
        accounts.append((uid, channel))
    result = run_event_conversion_bridge_once(batch_size=500)
    assert not result.error
    report = direct_entry_breakdown()
    assert report["complete"]
    assert all(report["platforms"][channel]["starts"] == 1 and report["platforms"][channel]["tariff_open"] == 1
               for channel in ("telegram", "vk", "max"))
    # Real canonical Stars and YooKassa local settlement paths, with only
    # the external provider response replaced by a synthetic fixture.
    from datetime import datetime, timedelta, timezone
    from services.payments import telegram_stars, verified_reconciliation

    buyer, _ = accounts[0]
    payload = telegram_stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = telegram_stars.parse_stars_payload(payload)
    telegram_stars.reserve_invoice_measurement(order)
    payment = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                   currency="XTR", telegram_charge_id="pg-direct-"+uuid.uuid4().hex)
    assert record_successful_stars_payment(**payment).completed
    assert record_successful_stars_payment(**payment).duplicate
    buyer, channel = accounts[1]
    quote = CheckoutQuote("pg-direct-"+uuid.uuid4().hex, buyer, "practice_start_7", 12300, "RUB", channel, "")
    assert reserve_checkout_quote(quote)
    provider = {"id": "pg-direct-"+uuid.uuid4().hex, "status": "succeeded", "paid": True,
                "amount": {"value": "123.00", "currency": "RUB"},
                "metadata": {"quote_version": QUOTE_VERSION, "intent_id": quote.intent_id, "kind": "tokens",
                             "user_id": str(buyer), "external_user_id": str(buyer),
                             "package_id": quote.package_id, "source": channel}}
    assert bind_checkout_payment(quote, provider)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=?", ((now-timedelta(seconds=10)).isoformat(), buyer))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(), quote.intent_id))
    # Do not let a local smoke hit an actual payment provider.
    with patch.object(verified_reconciliation, "verify_yookassa_webhook_with_provider", return_value=provider):
        for _ in range(2):
            paid = verified_reconciliation.record_verified_yookassa_webhook({"event": "payment.succeeded", "object": provider})
            assert paid.ok and paid.side_effects_done and paid.processing_status == "side_effects_done"
    run_event_conversion_bridge_once(batch_size=500)
    report = direct_entry_breakdown()
    assert report["complete"]
    assert report["platforms"]["telegram"]["paid"] == report["platforms"]["vk"]["paid"] == 1
    for uid, channel in accounts:
        log_runtime_event(uid, event_type="funnel_start_command", source=channel, payload={"platform": channel})
        log_runtime_event(uid, event_type="audio_listened", source=channel,
                          payload={"sequence_key": "demo", "source": "manual_confirmed"})
    assert not run_event_conversion_bridge_once(batch_size=500).error
    report = direct_entry_breakdown()
    assert report["complete"] and report["bridge_pending"] == 0
    assert all(report["platforms"][channel]["demo_ack"] == 0 for _, channel in accounts)
    # A stale projection cannot manufacture a purchase from a tariff event.
    uid, channel = accounts[2]
    with db() as conn:
        conn.execute("UPDATE growth_conversion_outbox SET conversion_type='payment_success' "
                     "WHERE conversion_type='tariff_open' AND user_id=?", (uid,))
    report = direct_entry_breakdown()
    assert not report["complete"] and report["evidence_conflicts"] == 1
    assert report["platforms"][channel]["paid"] == 0
    with db() as conn:
        conn.execute("UPDATE growth_conversion_outbox SET conversion_type='tariff_open' "
                     "WHERE conversion_type='payment_success' AND user_id=?", (uid,))
    assert direct_entry_breakdown()["complete"]
    # Fixed first 24/168-hour windows read exact canonical source times.
    external = 8_000_000_000+uuid.uuid4().int % 1_000_000_000
    uid = int(register_user_entry(external, platform="telegram", external_user_id=str(external)).user_id)
    prompt = handle_direct_measurement_entry(uid, platform="telegram", payload="acq_"+link["payload"])
    match = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", prompt or "")
    assert match and "включён" in (handle_direct_measurement_entry(uid, platform="telegram", payload=match.group(1)) or "")
    start_at = now-timedelta(hours=192)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=?", (start_at.isoformat(), uid))
    log_runtime_event(uid, event_type="audio_listened", source="telegram",
                      payload={"sequence_key": "demo", "source": "manual_confirmed"})
    log_runtime_event(uid, event_type="sub_menu_open", source="telegram", payload={})
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='audio_listened'",
                     ((start_at+timedelta(hours=23)).isoformat(), uid))
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='sub_menu_open'",
                     ((start_at+timedelta(hours=25)).isoformat(), uid))
    assert not run_event_conversion_bridge_once(batch_size=500).error
    report = direct_entry_breakdown()
    assert report["maturity"]["complete"] and report["maturity_168h"]["complete"]
    short, = report["maturity"]["items"]
    long, = report["maturity_168h"]["items"]
    assert short["mature_starts"] == long["mature_starts"] == 1
    assert short["mature_demo_ack"] == long["mature_demo_ack"] == 1
    assert short["mature_tariff_open"] == 0 and long["mature_tariff_open"] == 1
    # The same private aggregate owner serves direct CSV/review with no
    # chooser denominator and no native user/payment/receipt identifiers.
    from services.growth_conversion_runtime_report import build_local_conversion_export, build_local_creative_review
    from services.roles import grant_role, revoke_role
    actor = 8_000_000_000+uuid.uuid4().int % 1_000_000_000
    grant_role(actor, "marketing")
    try:
        import csv
        import io
        cutoff = now+timedelta(days=1)
        with patch("services.growth_autopilot._utc_now", return_value=cutoff) as clock:
            dated = build_local_conversion_export("month", staff_id=actor, horizon_hours=168, entry_kind="direct")
        assert clock.call_count == 1
        row, = csv.DictReader(io.StringIO(dated.decode("utf-8-sig")))
        assert row["period_start_utc"] == (cutoff-timedelta(days=30)).isoformat()
        assert row["observed_through_utc"] == cutoff.isoformat() and row["period"] == "month"
        raw = build_local_conversion_export("all", staff_id=actor, horizon_hours=168, entry_kind="direct")
        assert b"local_direct_first_party_only" in raw and b"first_hours_from_start" in raw
        assert b"choices" not in raw and str(uid).encode() not in raw
        text, next_page = build_local_creative_review("all", staff_id=actor, horizon_hours=168, entry_kind="direct")
        assert not next_page and "Прямые входы без сайта" in text
    finally:
        revoke_role(actor, "marketing")
    # An existing measured path must not inherit campaign evidence after a
    # native friend's invitation. Read legacy Telegram NULL-source markers
    # only as vetoes and preserve channel scoping on the real Postgres engine.
    from services.events import log_event
    from services.growth_conversion_hub import _measurement_declined_since
    from services.referrals import get_referrer
    from runtime import messenger_ingress, messenger_payloads

    uid_tg, _ = accounts[0]
    uid_vk, _ = accounts[1]
    with db() as conn:
        prior_tg = conn.execute("SELECT MAX(id) FROM events WHERE user_id=?", (uid_tg,)).fetchone()[0]
        prior_vk = conn.execute("SELECT MAX(id) FROM events WHERE user_id=?", (uid_vk,)).fetchone()[0]
    issued = datetime.now(timezone.utc)
    log_event(uid_tg, "funnel_start_command", {"platform": "telegram", "measurement_declined": True})
    with db() as conn:
        assert _measurement_declined_since(conn, user_id=uid_tg, platform="telegram", after_event_id=prior_tg)
        assert _measurement_declined_since(conn, user_id=uid_tg, platform="telegram", issued=issued)
        assert not _measurement_declined_since(conn, user_id=uid_tg, platform="vk", after_event_id=prior_tg)
        vk_external = conn.execute("SELECT external_user_id FROM user_channel_identities WHERE user_id=? AND platform='vk'",
                                   (uid_vk,)).fetchone()[0]
    event = {"object": {"message": {"from_id": int(vk_external), "peer_id": int(vk_external),
                                    "text": "pay", "ref": f"ref_v2_{uid_tg}", "ref_source": "metrotherapy"}}}
    extracted = messenger_payloads.extract_vk_message(event)
    assert extracted["referral_ref"] == f"ref_v2_{uid_tg}"
    ok, account, count = messenger_ingress._process_and_persist(
        platform="vk", event_key="pg-referral-" + uuid.uuid4().hex,
        payload=event, extracted=extracted, normalized_text="pay", event_type="message")
    assert ok and account == uid_vk and count > 0
    assert get_referrer(uid_vk) == uid_tg
    with db() as conn:
        assert _measurement_declined_since(conn, user_id=uid_vk, platform="vk", after_event_id=prior_vk)
        assert not _measurement_declined_since(conn, user_id=uid_vk, platform="telegram", after_event_id=prior_vk)
    print("POSTGRES_CI_NATIVE_REFERRAL_MEASUREMENT_RESET_OK")
    print("POSTGRES_CI_NATIVE_DIRECT_MEASUREMENT_OK")


def _exercise_atomic_global_budget_reservation() -> None:
    """Two competing claims in separate real PostgreSQL transactions."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from services import growth_budget_reservations as budget

    now = datetime.now(timezone.utc).replace(microsecond=0)
    day = now.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    identities = []
    for index in (1, 2):
        account = "ci-spend-" + uuid.uuid4().hex
        target = f"yandex_direct:{account}:{index}"
        with db() as conn:
            request_id = int(conn.execute(
                """INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,payload_json,
                   policy_json,status,requested_by,requested_at) VALUES(?,?,?,?,?,?,'approved',?,?) RETURNING id""",
                (uuid.uuid4().hex, "budget_change", "yandex_direct", str(index), "{}", "{}", 101, now.isoformat()),
            ).fetchone()[0])
            conn.execute("INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,claimed_at) VALUES(?,?,?,'claimed',?)",
                         (request_id, 102, target, now.isoformat()))
        identities.append((request_id, account, target))
    barrier = Barrier(2)

    def admit(identity: tuple[int, str, str]) -> bool:
        request_id, account, target = identity
        envelope = budget.SpendEnvelope(
            provider="yandex_direct", account_digest=budget.account_digest(account), scope="global", observed_day=day,
            observed_at=now, month_spent_minor=1000, day_spent_minor=100, month_required_minor=75200,
            day_required_minor=12300, weekly_gross_minor=12200, month_cap_minor=100000, day_cap_minor=20000,
            provider_evidence_digest=budget.evidence_digest({1: 1000}, {1: 100}, (), requested_weekly_minor=10000),
        )
        barrier.wait(timeout=10)
        try:
            budget.reserve_execution(request_id=request_id, target_key=target, envelope=envelope, now=now)
            return True
        except budget.BudgetAdmissionBlocked:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(admit, identities))
    if results.count(True) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED global spend reservation concurrency")
    with db() as conn:
        ids = tuple(item[0] for item in identities)
        assert conn.execute("SELECT COUNT(*) FROM growth_budget_reservations WHERE request_id IN (?,?)", ids).fetchone()[0] == 1
        # These synthetic claims do not execute any provider operation.
        conn.execute("UPDATE growth_apply_executions SET status='blocked' WHERE request_id IN (?,?)", ids)
    print("POSTGRES_CI_GLOBAL_BUDGET_RESERVATION_OK")


def _exercise_versioned_weekly_budget_policy() -> None:
    """Real Postgres atomic weekly admission, version check and unknown rollover."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    from services import growth_budget_reservations as budget

    now = datetime.now(timezone.utc).replace(microsecond=0)
    observed_day = now.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat()
    account = "ci-weekly-" + uuid.uuid4().hex
    before = budget.current_budget_policy()
    assert before.weekly_limit_minor == 500000 and not before.emergency_stop
    ids = []
    for i in (1, 2):
        with db() as conn:
            request_id = int(conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,payload_json,
                policy_json,status,requested_by,requested_at) VALUES(?,?,?,?,?,?,'approved',?,?) RETURNING id""",
                (uuid.uuid4().hex, "budget_change", "yandex_direct", str(i), "{}", "{}", 101, now.isoformat())).fetchone()[0])
            target = f"yandex_direct:{account}:{i}"
            conn.execute("INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,claimed_at) VALUES(?,?,?,'claimed',?)",
                         (request_id, 102, target, now.isoformat()))
            ids.append((request_id, target))

    def envelope(at, version, spent, commitment):
        budget.record_weekly_observation(account=account, observed_at=at, confirmed_expenses_minor=spent,
                                         active_commitments_minor=commitment, proposed_commitments_minor=commitment, digest="a"*64)
        return budget.SpendEnvelope(provider="yandex_direct", account_digest=budget.account_digest(account), scope="global",
            observed_day=at.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat(), observed_at=at,
            month_spent_minor=spent, day_spent_minor=0, month_required_minor=3000000, day_required_minor=commitment,
            weekly_gross_minor=500000, month_cap_minor=3000000, day_cap_minor=500000, provider_evidence_digest="b"*64,
            policy_version=version, week_start=budget.week_start(at), week_spent_minor=spent,
            week_commitments_minor=commitment, week_required_minor=spent+commitment, week_evidence_digest="a"*64)

    first_evidence = envelope(now, before.version, 200000, 300000)
    barrier = Barrier(2)

    def admit(entry):
        barrier.wait(timeout=10)
        try:
            budget.reserve_execution(request_id=entry[0], target_key=entry[1], envelope=first_evidence, now=now)
            return entry
        except budget.BudgetAdmissionBlocked:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, = [item for item in pool.map(admit, ids) if item is not None]
    loser = next(item for item in ids if item != winner)
    with patch("services.admin.is_superadmin", return_value=True):
        after = budget.change_budget_policy(expected_version=before.version, actor_id=101, weekly_limit_minor=400000)
        assert after["needs_reduction"] and after["available_minor"] is None
        with db() as conn:
            conn.execute("UPDATE growth_apply_executions SET status='unknown' WHERE request_id=?", (winner[0],))
        later = now + timedelta(days=7)
        later_evidence = envelope(later, after["policy"]["version"], 0, 100000)
        try:
            budget.reserve_execution(request_id=loser[0], target_key=loser[1], envelope=later_evidence, now=later)
        except budget.BudgetAdmissionBlocked as exc:
            assert "неподтверждённый" in str(exc)
        else:
            raise AssertionError("old unknown reservation was released on rollover")
        with db() as conn:
            conn.execute("UPDATE growth_apply_executions SET status='verified' WHERE request_id=?", (winner[0],))
        budget.reserve_execution(request_id=loser[0], target_key=loser[1], envelope=later_evidence, now=later)
        budget.change_budget_policy(expected_version=after["policy"]["version"], actor_id=101, weekly_limit_minor=500000)
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='blocked' WHERE request_id IN (?,?)", (ids[0][0],ids[1][0]))
        conn.execute("DELETE FROM growth_budget_weekly_observation WHERE id=1 AND account_digest=?", (budget.account_digest(account),))
    print("POSTGRES_CI_WEEKLY_BUDGET_POLICY_OK")


def _exercise_scoped_growth_budget_policy() -> None:
    """Actual Postgres scoped limits, policy CAS and atomic spend admission."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from services import growth_budget_reservations as budget, admin_growth_budget_ui as ui

    account = "ci-scoped-" + uuid.uuid4().hex
    selector = "campaign:yandex_direct:" + budget.account_digest(account) + ":1"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ids = []
    for i in (1, 2):
        with db() as conn:
            request_id = int(conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,payload_json,
                policy_json,status,requested_by,requested_at) VALUES(?,?,?,?,?,?,'approved',?,?) RETURNING id""",
                (uuid.uuid4().hex, "budget_change", "yandex_direct", str(i), "{}", "{}", 101, now.isoformat())).fetchone()[0])
            target = f"yandex_direct:{account}:{i}"
            conn.execute("INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,claimed_at) VALUES(?,?,?,'claimed',?)",
                         (request_id, 102, target, now.isoformat()))
            ids.append((request_id, target))

    def envelope(version):
        budget.record_weekly_observation(account=account, observed_at=now, confirmed_expenses_minor=200000,
                                         active_commitments_minor=300000, proposed_commitments_minor=300000,
                                         digest="a"*64, campaign_exposures_minor={1:250000, 2:250000})
        return budget.SpendEnvelope(provider="yandex_direct", account_digest=budget.account_digest(account), scope="global",
            observed_day=now.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat(), observed_at=now,
            month_spent_minor=200000, day_spent_minor=0, month_required_minor=3000000, day_required_minor=300000,
            weekly_gross_minor=500000, month_cap_minor=3000000, day_cap_minor=500000, provider_evidence_digest="b"*64,
            policy_version=version, week_start=budget.week_start(now), week_spent_minor=200000,
            week_commitments_minor=300000, week_required_minor=500000, week_evidence_digest="a"*64)

    with patch("services.admin.is_superadmin", return_value=True), patch.object(settings, "BOT_TOKEN", "isolated-budget-ci-token"):
        first = budget.current_budget_policy()
        _, signed = ui.make_preview(101, "telegram", action="cap", selector=selector, amount=249999)
        saved = ui.confirm(101, "telegram", signed)
        assert saved["policy"]["version"] == first.version + 1 and saved["local_limits"][selector] == 249999
        old = envelope(first.version + 1)
        try:
            budget.reserve_execution(request_id=ids[0][0], target_key=ids[0][1], envelope=old, now=now)
        except budget.BudgetAdmissionBlocked as exc:
            assert "кампании" in str(exc)
        else:
            raise AssertionError("scoped cap exceeded")
        _, signed = ui.make_preview(101, "telegram", action="cap", selector=selector, amount=250000)
        saved = ui.confirm(101, "telegram", signed)
        exact = envelope(saved["policy"]["version"])
        barrier = Barrier(2)

        def admit(entry):
            barrier.wait(timeout=10)
            try:
                budget.reserve_execution(request_id=entry[0], target_key=entry[1], envelope=exact, now=now)
                return True
            except budget.BudgetAdmissionBlocked:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(admit, ids)).count(True) == 1
        _, signed = ui.make_preview(101, "telegram", action="cap", selector=selector, amount=None)
        cleared = ui.confirm(101, "telegram", signed)
        assert cleared["local_limits"] == {} and cleared["policy"]["weekly_limit_minor"] == 500000
        assert cleared["local_limits_history"][0]["new_limit_minor"] is None
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='blocked' WHERE request_id IN (?,?)", (ids[0][0],ids[1][0]))
        conn.execute("DELETE FROM growth_budget_weekly_observation WHERE id=1 AND account_digest=?", (budget.account_digest(account),))
        conn.execute("DELETE FROM growth_budget_scope_observation WHERE id=1 AND account_digest=?", (budget.account_digest(account),))
    print("POSTGRES_CI_SCOPED_BUDGET_POLICY_OK")


def _exercise_gift_payment_claim_and_refund_ltv() -> None:
    """Canonical provider-event handlers only: no external payment or refund calls."""
    from datetime import datetime, timedelta, timezone

    from services.gift_claims import claim_gift_token, create_gift_checkout_token, mark_gift_paid
    from services.growth_unit_economics import read_commercial_economics_in_conn
    from services.payments.yookassa_refunds import record_yookassa_refund

    suffix = uuid.uuid4().hex
    buyer = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
    recipient = buyer + 1
    sku = "practice_start_7"
    price = current_price(sku).rub
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = (now - timedelta(days=190)).isoformat()

    def gift(index: int) -> tuple[str, str, dict[str, Any]]:
        token = create_gift_checkout_token(buyer_user_id=buyer, package_id=sku)
        payment_id = f"postgres-gift-{suffix}-{index}"
        event = {"event": "payment.succeeded", "object": {
            "id": payment_id, "status": "succeeded", "amount": {"currency": "RUB", "value": f"{price}.00"},
            "metadata": {"project": "metrotherapy", "kind": "tokens", "user_id": str(buyer),
                         "external_user_id": str(buyer), "source": "telegram", "package_id": sku, "gift_token": token},
        }}
        assert record_yookassa_webhook(event).side_effects_done
        with db() as conn:
            stamped = conn.execute("SELECT paid_at FROM gift_claims WHERE gift_token=?", (token,)).fetchone()[0]
        assert isinstance(stamped, str) and datetime.fromisoformat(stamped).tzinfo is not None
        # Both replay paths preserve the first paid clock value, even when the
        # canonical owner is called again with a distinct clock reading.
        with patch("services.gift_claims.utc_now_iso", return_value=(now + timedelta(seconds=5)).isoformat()):
            mark_gift_paid(gift_token=token, buyer_user_id=buyer, package_id=sku, provider="yookassa",
                           provider_payment_id=payment_id, source_platform="telegram")
        assert record_yookassa_webhook(event).side_effects_done
        with db() as conn:
            assert conn.execute("SELECT paid_at FROM gift_claims WHERE gift_token=?", (token,)).fetchone()[0] == stamped
            # Isolated fixture clock: age actual canonical capture+gift facts
            # to make all six horizons mature without waiting 180 days.
            conn.execute("UPDATE payments SET created_at=?,granted_at_utc=?,side_effects_done_at_utc=? WHERE provider_charge_id=?",
                         (first, first, first, payment_id))
            conn.execute("UPDATE gift_claims SET paid_at=? WHERE gift_token=?", (first, token))
        return token, payment_id, event

    def refund(payment_id: str, index: int):
        return record_yookassa_refund({"event": "refund.succeeded", "object": {
            "id": f"postgres-gift-refund-{suffix}-{index}", "status": "succeeded", "payment_id": payment_id,
            "amount": {"currency": "RUB", "value": f"{price}.00"},
        }})

    claimed_token, claimed_id, _ = gift(1)
    assert claim_gift_token(gift_token=claimed_token, recipient_user_id=recipient, platform="telegram").ok
    with db() as conn:
        claimed_at = conn.execute("SELECT claimed_at FROM gift_claims WHERE gift_token=?", (claimed_token,)).fetchone()[0]
    assert isinstance(claimed_at, str) and datetime.fromisoformat(claimed_at).tzinfo is not None
    with patch("services.gift_claims.utc_now_iso", return_value=(now + timedelta(seconds=5)).isoformat()):
        assert claim_gift_token(gift_token=claimed_token, recipient_user_id=recipient, platform="telegram").ok
    assert not claim_gift_token(gift_token=claimed_token, recipient_user_id=recipient+1, platform="telegram").ok
    assert get_wallet(recipient).available_tokens == package_by_id(sku).tokens
    with db() as conn:
        assert conn.execute("SELECT claimed_at FROM gift_claims WHERE gift_token=?", (claimed_token,)).fetchone()[0] == claimed_at

    unclaimed_token, unclaimed_id, event = gift(2)
    assert refund(unclaimed_id, 2).processing_status == "refunded"
    assert refund(unclaimed_id, 2).processing_status == "refunded"
    assert record_yookassa_webhook(event).processing_status == "refunded"
    assert not claim_gift_token(gift_token=unclaimed_token, recipient_user_id=recipient, platform="telegram").ok
    with db() as conn:
        report = read_commercial_economics_in_conn(conn, user_id=buyer)
        beneficiary = read_commercial_economics_in_conn(conn, user_id=recipient)
    rub = report["currencies"]["RUB"]
    assert all(rub["ltv_minor"][str(days)] == f"{price*100}.0000" for days in (7,14,30,60,90,180))
    assert rub["ltv_evidence"]["7"]["mature_buyers"] == 1
    assert beneficiary["currencies"]["RUB"]["ltv_evidence"]["7"]["status"] == "no_eligible_buyers"
    # Provider-refunded but already-claimed gift needs local reconciliation;
    # neither false zero nor a false net amount is allowed.
    assert refund(claimed_id, 1).processing_status == "refund_action_required"
    with db() as conn:
        assert read_commercial_economics_in_conn(conn, user_id=buyer)["currencies"]["RUB"]["ltv_minor"]["7"] is None
    print("POSTGRES_CI_GIFT_PAYMENT_CLAIM_REFUND_LTV_OK")


def _exercise_admin_destination_link_concurrency() -> None:
    from services.admin_ad_links import create_selected_ad_link, resolve_ad_link_payload

    callback = "isolated-ci-link-" + uuid.uuid4().hex
    barrier = Barrier(2)

    def issue(_: int) -> dict[str, Any]:
        barrier.wait(timeout=10)
        return create_selected_ad_link("vk_ads", "vk", actor_id=101, callback_id=callback)

    with patch("services.admin.is_superadmin", return_value=True), patch.object(settings, "VK_GROUP_ID", "123"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(issue, (1, 2))
        assert first["id"] == second["id"] and first["direct_targets"] == second["direct_targets"]
        assert first["direct_targets"][0]["platform"] == "vk"
        assert resolve_ad_link_payload(first["payload"])["destination_messenger"] == "vk"
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM admin_ad_links WHERE id=? AND request_digest<>''", (first["id"],)).fetchone()[0] == 1
    print("POSTGRES_CI_ADMIN_DESTINATION_LINK_IDEMPOTENCY_OK")


def _exercise_metrika_goal_claim_and_reconciliation() -> None:
    from datetime import datetime, timedelta, timezone
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    import requests
    from services import growth_apply_gateway as gateway, growth_apply_review as review
    from services.growth_goal_mapping import SITE_GOALS, desired_site_goals
    from services.growth_yandex_metrika import MetrikaBlocked

    counter = 100000000 + uuid.uuid4().int % 900000000
    goals, posts = [], []
    lost = False

    def reply(body):
        return SimpleNamespace(status_code=200, json=lambda: body)

    def get(url, **kwargs):
        assert not kwargs["allow_redirects"]
        if url.endswith("/goals"):
            return reply({"goals": list(goals)})
        return reply({"counter": {"id": counter, "status": "Active", "permission": "own"}})

    def post(url, **kwargs):
        assert url.endswith(f"/{counter}/goals") and not kwargs["allow_redirects"]
        body = kwargs["json"]
        assert body["goal"] in desired_site_goals()
        posts.append(body)
        goal = {"id": len(posts), "status": "Active", **body["goal"]}
        goals.append(goal)
        if lost:
            raise requests.Timeout("isolated CI synthetic lost acknowledgement")
        return reply({"goal": goal})

    with TemporaryDirectory(prefix="metro-metrika-ci-") as temp:
        token = Path(temp) / "oauth.json"
        token.write_text(json.dumps({"access_token": "isolated-ci-no-provider", "token_type": "bearer",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(), "scope": "metrika:read metrika:write"}))
        token.chmod(0o600)
        env = {"GROWTH_METRIKA_ENABLED": "1", "GROWTH_METRIKA_COUNTER_ID": str(counter),
               "GROWTH_METRIKA_GOAL_WRITES_ENABLED": "1", "GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED": "0", "GROWTH_YANDEX_OAUTH_TOKEN_FILE": str(token),
               "GROWTH_APPLY_KILL_SWITCH": "0", "GROWTH_GLOBAL_KILL_SWITCH": "0", "GROWTH_EXECUTION_MODE": "approval_required"}
        with patch.dict(os.environ, env), patch("services.admin.is_superadmin", side_effect=lambda uid: uid in {101,102}), \
                patch("services.growth_apply_review.is_superadmin", side_effect=lambda uid: uid in {101,102}), \
                patch("requests.get", get), patch("requests.post", post):
            def approve(code):
                request = gateway.create_metrika_goal_request(actor=101, counter_id=counter, code=code)
                confirmation = review.prepare_review_confirmation(request_id=request["id"], decision="approve", admin_id=102)
                review.consume_review_confirmation(token=confirmation["token"], admin_id=102)
                return request["id"]

            request_id = approve(SITE_GOALS[0]); barrier = Barrier(2)

            def attempt(_: int):
                barrier.wait(timeout=10)
                try:
                    return gateway.execute_metrika_goal(request_id=request_id, actor=102)["status"]
                except MetrikaBlocked:
                    return "duplicate_blocked"

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(attempt, (1, 2)))
            assert sorted(outcomes) == ["duplicate_blocked", "verified"] and len(posts) == 1
            lost = True
            uncertain = approve(SITE_GOALS[1])
            assert gateway.execute_metrika_goal(request_id=uncertain, actor=102)["status"] == "unknown"
            assert gateway.reconcile_metrika_goal_execution(request_id=uncertain, actor=102)["status"] == "verified"
            assert len(posts) == 2
            lost = False
            with patch.dict(os.environ, {"GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED": "1", "GROWTH_APPLY_REQUIRE_DISTINCT_APPROVER": "1"}):
                own_request = gateway.create_metrika_goal_request(actor=101, counter_id=counter, code=SITE_GOALS[2])["id"]
                own_confirmation = review.prepare_review_confirmation(request_id=own_request, decision="approve", admin_id=101, owner_private=True)
                own_approved = review.consume_review_confirmation(token=own_confirmation["token"], admin_id=101, owner_private=True)["request"]
                assert own_approved["decision_reason"] == "telegram_metrika_owner_two_step_approve"
                assert not own_approved["dispatch_allowed"] and len(posts) == 2
                try:
                    gateway.execute_metrika_goal(request_id=own_request, actor=102)
                except MetrikaBlocked:
                    pass
                else:
                    raise AssertionError("separate actor cannot execute owner approval")
                assert gateway.execute_metrika_goal(request_id=own_request, actor=101)["status"] == "verified"
                assert len(posts) == 3
    print("POSTGRES_CI_METRIKA_GOAL_CLAIM_RECONCILIATION_OK")
    print("POSTGRES_CI_METRIKA_OWNER_PRIVATE_APPROVAL_OK")



def _exercise_advertising_funding_requests() -> None:
    from datetime import datetime, timedelta, timezone
    from services import growth_funding_requests as funding
    from services.growth_funding_account import AdvertisingFundingCapabilities
    from services.growth_budget_reservations import current_budget_policy

    account = "synthetic-funding-" + uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    policy = current_budget_policy()
    cap = AdvertisingFundingCapabilities("yandex_direct", account, transactions_read_supported=True,
        supported_currencies=("RUB",), minimum_amount_minor=100, maximum_amount_minor=100000,
        verified=True, verified_at=now, account_identity_verified=True,
        manual_provider_url="https://direct.yandex.ru/")
    args = dict(actor_id=101, provider="yandex_direct", account_id=account,
                amount_minor=50000, currency="RUB")
    gate=Barrier(2)
    with patch.object(funding, "_now", return_value=now), patch.object(funding, "read_funding_account", return_value=cap), \
         patch("services.admin.is_platform_admin", return_value=True), \
         patch("services.growth_apply_gateway.require_campaign_operator"):
        def submit(key: int):
            gate.wait(timeout=10)
            try:
                return funding.prepare_funding_request(**args, idempotency_key=f"request-{account}-{key}")
            except funding.FundingRequestBlocked:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            result, = [r for r in pool.map(submit, (1, 2)) if r is not None]
        request = result["request_id"]
        confirmed=funding.confirm_funding_request(actor_id=101,request_id=request,confirmation_token=result["confirmation_token"])
        assert confirmed["status"]=="manual_provider_payment_required"
        assert funding.verify_funding_request(actor_id=101,request_id=request)["status"]=="reconciliation_required"
        evidence=funding.FundingProviderEvidence("yandex_direct",account,request,50000,"RUB",
            "transaction-"+account,"credited",now,now,"a"*64)
        with patch.object(funding,"read_provider_funding_evidence",return_value=replace(evidence,request_id="foreign")):
            assert funding.verify_funding_request(actor_id=101,request_id=request)["status"]=="reconciliation_required"
        with patch.object(funding,"read_provider_funding_evidence",return_value=evidence):
            verified=funding.verify_funding_request(actor_id=101,request_id=request)
        assert verified["status"]=="credited" and funding.read_funding_request(actor_id=101,request_id=request)==verified
        assert current_budget_policy()==policy
        # Real transactional expiry without admin navigation or financial I/O.
        pending = funding.prepare_funding_request(**args, idempotency_key="expiry-"+account)
        other = account + "-handoff"
        with patch.object(funding,"read_funding_account",return_value=replace(cap,account_id=other)):
            handoff = funding.prepare_funding_request(**{**args,"account_id":other},idempotency_key="handoff-"+account)
            funding.confirm_funding_request(actor_id=101,request_id=handoff["request_id"],confirmation_token=handoff["confirmation_token"])
        with patch.object(funding,"_now",return_value=now+timedelta(hours=25)), \
             patch.object(funding,"read_funding_account",side_effect=AssertionError("no provider read during sweep")), \
             patch.object(funding,"read_provider_funding_evidence",side_effect=AssertionError("no payment read during sweep")), \
             patch.object(funding,"_actor",side_effect=AssertionError("no interactive actor during sweep")):
            with ThreadPoolExecutor(max_workers=2) as pool:
                swept=list(pool.map(lambda _: funding.sweep_expired_funding_requests(limit=1),range(2)))
            assert sum(r["expired"] for r in swept)==1 and sum(r["reconciliation_required"] for r in swept)==1
            assert funding.sweep_expired_funding_requests()=={"expired":0,"reconciliation_required":0}
            with db() as conn:
                for item, status, version in ((pending,"expired",2),(handoff,"reconciliation_required",3)):
                    row=conn.execute("SELECT status,version,credited_at,evidence_digest FROM growth_funding_requests WHERE request_id=?",(item["request_id"],)).fetchone()
                    assert dict(row)=={"status":status,"version":version,"credited_at":None,"evidence_digest":None}
                    assert conn.execute("SELECT count(*) AS n FROM growth_funding_request_history WHERE request_id=?",(item["request_id"],)).fetchone()["n"]==version
        assert current_budget_policy()==policy
    # A separate, owner-scoped keyset list must not hide an older unresolved handoff.
    later = now + timedelta(hours=25)
    third_account = account + "-attention"
    with patch.object(funding,"_now",return_value=later), \
         patch.object(funding,"read_funding_account",return_value=replace(cap,account_id=third_account,verified_at=later)), \
         patch("services.admin.is_platform_admin",return_value=True), patch("services.growth_apply_gateway.require_campaign_operator"):
        third=funding.prepare_funding_request(**{**args,"account_id":third_account},idempotency_key="attention-"+account)
        funding.confirm_funding_request(actor_id=101,request_id=third["request_id"],confirmation_token=third["confirmation_token"])
        with patch.object(funding,"read_funding_account",side_effect=AssertionError("attention must be local")):
            oldest=funding.read_funding_attention(actor_id=101,limit=1)
            assert oldest["count"]==2 and oldest["items"][0]["request_id"]==handoff["request_id"]
            assert oldest["items"][0]["status"]=="reconciliation_required" and oldest["items"][0]["manual_provider_url"] is None
            page=funding.read_funding_attention(actor_id=101,cursor=oldest["next_cursor"],limit=1)
            assert page["items"][0]["request_id"]==third["request_id"] and page["next_cursor"] is None
            assert funding.read_funding_attention(actor_id=102)["count"]==0
            try:
                funding.read_funding_attention(actor_id=102,cursor=oldest["next_cursor"])
            except funding.FundingRequestBlocked:
                pass
            else:
                raise AssertionError("foreign attention cursor exposed request")
    print("POSTGRES_CI_ADVERTISING_FUNDING_ATTENTION_OK")
    print("POSTGRES_CI_ADVERTISING_FUNDING_REQUESTS_OK")
    print("POSTGRES_CI_ADVERTISING_FUNDING_EXPIRY_OK")



def _exercise_direct_balance_observation() -> None:
    from types import SimpleNamespace
    from services import growth_yandex_balance as balance
    from services.growth_budget_reservations import current_budget_policy

    account = "synthetic-balance-" + uuid.uuid4().hex
    policy = current_budget_policy()
    body = json.dumps({"data": {"Accounts": [{"AccountID": 42, "Login": account, "Amount": 901,
        "Currency": "RUB", "Email": "synthetic-private@example.invalid"}]}}).encode()
    response = SimpleNamespace(status_code=200, iter_content=lambda **_: [body], close=lambda: None)
    with patch.dict(os.environ, {"GROWTH_YANDEX_CLIENT_LOGIN": account, "GROWTH_YANDEX_OAUTH_TOKEN_FILE": "",
                                 "GROWTH_YANDEX_TOKEN": "synthetic-balance-oauth", "GROWTH_YANDEX_TOKEN_EXPIRES_AT": "2099-01-01T00:00:00+00:00"}), \
         patch("services.growth_autopilot._require_provider_report", return_value=True), \
         patch.object(balance.requests, "post", return_value=response) as post:
        assert balance.read_direct_balance_snapshot(101)["state"]=="NOT_OBSERVED"
        result=balance.probe_direct_balance(101)
        assert result["state"]=="OBSERVED" and result["amount_minor"]==90100
        assert balance.read_direct_balance_snapshot(101)=={**result,"state":"HISTORICAL_OBSERVATION"}
        assert post.call_count==1 and not result["financial_write_authorized"]
        from services import growth_funding_requests as funding
        from services.growth_funding_account import read_funding_account_identity
        with patch("services.admin.is_platform_admin", return_value=True), patch("services.growth_apply_gateway.require_campaign_operator"):
            identity=read_funding_account_identity(101,"yandex_direct",account)
            assert identity["state"]=="RECENT_ACCOUNT_IDENTITY" and identity["account_currency"]=="RUB"
            args=dict(actor_id=101,provider="yandex_direct",account_id=account,amount_minor=50000,currency="RUB",idempotency_key="pg-plan-"+uuid.uuid4().hex)
            plan=funding.prepare_funding_plan(**args)
            assert plan["status"]=="planning_local_only" and plan["manual_provider_url"] is None
            plan_gate=Barrier(2)
            def handoff(_):
                plan_gate.wait(timeout=10)
                return funding.confirm_funding_plan(actor_id=101,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(handoff,(1,2)))
            assert sum(item["official_cabinet_url"]=="https://direct.yandex.ru/" for item in results)==1
            try:
                funding.verify_funding_request(actor_id=101,request_id=plan["request_id"])
            except funding.FundingRequestBlocked:
                pass
            else:
                raise AssertionError("local plan entered payment verification")
            cancelled=funding.cancel_funding_request(actor_id=101,request_id=plan["request_id"])
            assert cancelled["status"]=="cancelled" and cancelled["credited_at"] is None
            assert post.call_count==1
        print("POSTGRES_CI_FUNDING_LOCAL_PLANNING_OK")
        from datetime import datetime, timedelta, timezone
        from services.growth_autopilot_core import direct_depletion_forecast
        from services.growth_funding_warnings import change_warning_policy, read_warning_policy, record_verified_forecast
        with patch("services.admin.is_platform_admin", return_value=True), patch("services.growth_apply_gateway.require_campaign_operator"):
            settings = read_warning_policy(101)
            updated = change_warning_policy(101, mode="recommend", threshold_minor=100000,
                expected_version=settings["version"], account_tag=settings["account_tag"])
            assert updated["version"] == 1 and not updated["autotopup_enabled"]
            from services.growth_funding_notification_preference import change_notification_preference, read_notification_preference
            from services.messenger.entrypoints import register_user_entry
            register_user_entry(101, platform="telegram", external_user_id="101")
            preference = read_notification_preference(101)
            assert not preference["opt_in"] and not preference["delivery_supported"]
            consent = change_notification_preference(101, enabled=True, expected_version=preference["version"],
                account_tag=preference["account_tag"], platform="telegram", private_recipient="101", source_id="pg-ci-consent")
            assert consent["opt_in"] and not consent["delivery_queued"] and not consent["delivered"]
            with db() as conn:
                outbox_count=conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0]
                bound=conn.execute("SELECT evidence_digest FROM growth_direct_balance_observation WHERE account_digest=?",
                                   (balance._digest(account),)).fetchone()[0]
            now=datetime.now(timezone.utc)
            until=now.astimezone(balance.ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)
            daily={until-timedelta(days=i):10000 for i in range(30)}
            evidence={"balance":result,"reason":None,"account_digest":balance._digest(account),"observation_digest":bound,
                      "as_of":now.isoformat(),"until":until,"daily_spend_minor":daily,"weekly_commitments_minor":70000}
            forecast=direct_depletion_forecast(balance_minor=90100,daily_spend_minor=daily,weekly_commitments_minor=70000,until=until)
            gate=Barrier(2)
            def warning(_):
                gate.wait(timeout=10)
                return record_verified_forecast(101,evidence=evidence,forecast=forecast)
            with ThreadPoolExecutor(max_workers=2) as pool:
                assert sorted(pool.map(warning,(1,2)))==["ALREADY_RECORDED","RECORDED"]
            assert read_warning_policy(101)["warning"]["notification_state"]=="TRANSPORT_UNPROVEN" and post.call_count==1
            readiness=read_notification_preference(101)
            assert readiness["episode_state"]=="LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED"
            assert "ACCEPTANCE_RECONCILIATION_UNPROVEN" in readiness["transport_blockers"]
            assert not readiness["delivery_supported"] and not readiness["delivery_queued"] and not readiness["delivered"]
            with db() as conn:
                assert conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0]==outbox_count
            # Enable only inside this isolated PG fixture; no real bot or network.
            from services.messenger import delivery_pool, funding_warning_delivery
            from types import SimpleNamespace
            from unittest.mock import AsyncMock
            with patch.dict(os.environ, {"GROWTH_FUNDING_WARNING_DELIVERY_ENABLED":"1"}):
                updated=change_warning_policy(101, mode="recommend", threshold_minor=110000,
                    expected_version=updated["version"], account_tag=updated["account_tag"])
                assert record_verified_forecast(101,evidence=evidence,forecast=forecast)=="RECORDED"
                assert read_notification_preference(101)["dispatch_state"]=="QUEUED"
                item=delivery_pool.claim_stream_head(platform="telegram")
                assert item is not None and item.origin=="funding_warning" and item.attempts==1
                sender=SimpleNamespace(send_text=AsyncMock(return_value=SimpleNamespace(message_id=7,chat=SimpleNamespace(id=101,type="private"))))
                assert asyncio.run(funding_warning_delivery.deliver(item,sender))
                sender.send_text.assert_awaited_once()
                assert read_notification_preference(101)["dispatch_state"]=="ACCEPTED"
                assert delivery_pool.claim_stream_head(platform="telegram") is None
                assert not read_notification_preference(101)["delivered"]
                print("POSTGRES_CI_FUNDING_ONE_SHOT_ACCEPTANCE_OK")
            # Verify the durable hourly claim against PostgreSQL as well as
            # SQLite. Provider input remains the sealed synthetic evidence above.
            from services import growth_funding_warnings as warning_owner
            with patch.dict(os.environ, {"GROWTH_FUNDING_WARNING_DELIVERY_ENABLED":"1", "GROWTH_FUNDING_MONITOR_ENABLED":"1"}):
                updated=change_warning_policy(101, mode="recommend", threshold_minor=120000,
                    expected_version=updated["version"], account_tag=updated["account_tag"])
                def synthetic_forecast(*, staff_id, expected_monitor, extra_authorize):
                    extra_authorize()
                    return {"forecast":forecast, "warning":record_verified_forecast(staff_id,evidence=evidence,
                        forecast=forecast,expected_monitor=expected_monitor)}
                with patch("services.growth_autopilot.build_provider_depletion_forecast",side_effect=synthetic_forecast) as probe:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        statuses=list(pool.map(lambda _:warning_owner.run_scheduled_funding_warning(),(1,2)))
                    assert sorted(statuses)==["ALREADY_CHECKED","RECORDED"] and probe.call_count==1
                    assert warning_owner.run_scheduled_funding_warning()=="ALREADY_CHECKED"
                assert warning_owner.funding_monitor_snapshot(101)["state"]=="RECORDED"
                pending=delivery_pool.claim_stream_head(platform="telegram")
                assert pending is not None and pending.origin=="funding_warning"
                delivery_outbox.release_delivery_lease(pending)
                assert delivery_pool.claim_stream_head(platform="telegram") is None
                print("POSTGRES_CI_FUNDING_MONITOR_HOURLY_CLAIM_OK")
            disabled=change_notification_preference(101, enabled=False, expected_version=consent["version"],
                account_tag=consent["account_tag"], platform="telegram", private_recipient="101", source_id="pg-ci-revoke")
            assert not disabled["opt_in"] and not disabled["delivery_supported"] and disabled["episode_state"]=="CONSENT_OFF"
    with db() as conn:
        row=conn.execute("SELECT * FROM growth_direct_balance_observation WHERE account_digest=?",
                         (balance._digest(account),)).fetchone()
        assert row["provider_account_id"]==42 and row["amount_minor"]==90100 and row["currency"]=="RUB"
        assert account not in str(dict(row)) and "synthetic-balance-oauth" not in str(dict(row))
    assert current_budget_policy()==policy
    print("POSTGRES_CI_DIRECT_BALANCE_OBSERVATION_OK")
    print("POSTGRES_CI_FUNDING_WARNING_POLICY_CONCURRENCY_OK")
    print("POSTGRES_CI_FUNDING_NOTIFICATION_CONSENT_OK")


def _exercise_vk_funding_local_plan() -> None:
    from tempfile import TemporaryDirectory
    from time import time
    from types import SimpleNamespace
    from services import growth_funding_requests as funding
    from services import growth_vk_balance as balance
    from services import growth_vk_campaigns as vk
    from services import growth_vk_oauth as oauth
    from services.growth_budget_reservations import current_budget_policy

    account = str(10**10 + uuid.uuid4().int % 10**10)
    policy = current_budget_policy()
    def response(body):
        raw = json.dumps(body).encode()
        return SimpleNamespace(status_code=200,iter_content=lambda **_: [raw],close=lambda:None)
    user = {"id":int(account),"currency":"RUB","account":{"id":int(account)+1,"currency":"RUB",
            "balance":"1500.00","currency_balance_hold":"0.00"}}
    with TemporaryDirectory(prefix="metro-vk-funding-ci-") as temp:
        path=Path(temp)/"protected.json"
        path.write_text(json.dumps({"client_id":"pg-vk-fixture-client","client_secret":"pg-vk-fixture-secret",
            "obtained_at":int(time()),"tokens":{"access_token":"pg-vk-fixture-token","refresh_token":"pg-vk-fixture-refresh",
            "token_type":"Bearer","expires_in":86400}}))
        path.chmod(0o600)
        config={"GROWTH_VK_ADS_ENABLED":"1","GROWTH_VK_ADS_ACCOUNT_ID":account,"GROWTH_VK_ADS_OAUTH_TOKEN_FILE":str(path)}
        with patch.dict(os.environ,config), patch("services.admin.is_platform_admin",return_value=True), \
             patch("services.growth_apply_gateway.require_campaign_operator"), patch("services.growth_provider_readiness._require_provider_report",return_value=True), \
             patch.object(vk.requests,"get",side_effect=[response(user),response({"count":0,"offset":0,"items":[]})]) as get, \
             patch.object(oauth.requests,"post",side_effect=AssertionError("no monetary or refresh call")) as post:
            observed=balance.probe_vk_funding_balance(101)
            assert observed["state"]=="OBSERVED" and observed["amount_minor"]==150000
            assert balance.read_vk_balance_snapshot(101)["state"]=="HISTORICAL_OBSERVATION"
            plan=funding.prepare_funding_plan(actor_id=101,provider="vk_ads",account_id=account,
                    amount_minor=50000,currency="RUB",idempotency_key="pg-vk-"+account)
            gate=Barrier(2)
            def handoff(_):
                gate.wait(timeout=10)
                return funding.confirm_funding_plan(actor_id=101,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(handoff,(1,2)))
            assert sum(item["official_cabinet_url"]=="https://ads.vk.com/" for item in results)==1
            assert all(item["credited_at"] is None and item["manual_provider_url"] is None for item in results)
            assert funding.cancel_funding_request(actor_id=101,request_id=plan["request_id"])["status"]=="cancelled"
            assert get.call_count==2 and post.call_count==0
            with db() as conn:
                raw=conn.execute("SELECT value FROM engine_state WHERE key=?",(balance._key(account),)).fetchone()[0]
                assert "pg-vk-fixture-token" not in raw and "pg-vk-fixture-secret" not in raw and account not in raw
                row=conn.execute("SELECT credited_at,evidence_digest,external_transaction_digest FROM growth_funding_requests WHERE request_id=?",(plan["request_id"],)).fetchone()
                assert all(row[key] is None for key in ("credited_at","evidence_digest","external_transaction_digest"))
        # Reopen the exact existing base-report read as owner on the same
        # PostgreSQL canonical observation lock. Synthetic GET only; the
        # resulting aggregate cannot be credited or admitted as gross spend.
        report_id=11
        totals={"shows":100,"clicks":2,"spent":"7.00"}
        report={"count":1,"offset":0,"items":[{"id":report_id,"user_id":int(account),"total":{"base":totals}}],
                "total":{"base":totals}}
        with patch.dict(os.environ,config), patch("services.growth_provider_readiness._require_provider_report",return_value=True), \
             patch.object(vk.requests,"get",side_effect=[response(user),response({"count":1,"offset":0,"items":[{"id":report_id}]}),response(report)]) as get, \
             patch.object(oauth.requests,"post",side_effect=AssertionError("no monetary or refresh call")) as post:
            snapshot=balance.probe_vk_report(101)
            assert snapshot["report_observation"]=="OBSERVATION_SAVED"
            assert snapshot["statistics"]["spend_verified"] is False
            assert get.call_count==3 and post.call_count==0
        with patch.dict(os.environ,config), patch("services.growth_provider_readiness._require_provider_report",return_value=True), \
             patch.object(vk.requests,"get",side_effect=AssertionError("no historical provider read")), \
             patch.object(oauth.requests,"post",side_effect=AssertionError("no historical provider write")):
            saved=balance.read_vk_report_observations(101)
            assert saved["state"]=="HISTORICAL_OBSERVATIONS" and saved["rows"][0]["reported_spend_minor"]==700
            assert saved["rows"][0]["reported_average_daily_minor"]==100 and not saved["spend_verified"]
            with db() as conn:
                raw=conn.execute("SELECT value FROM engine_state WHERE key=?",(balance._report_key(account),)).fetchone()[0]
                assert "pg-vk-fixture-token" not in raw and "pg-vk-fixture-secret" not in raw and account not in raw
    assert current_budget_policy()==policy
    print("POSTGRES_CI_VK_FUNDING_LOCAL_PLANNING_OK")
    print("POSTGRES_CI_VK_BASE_REPORT_HISTORY_OK")


def _exercise_nested_postgres_scope() -> None:
    marker = "pg-ci-nested-transaction-" + uuid.uuid4().hex
    try:
        with db() as outer:
            outer.execute("INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?)", (marker,"outer",0))
            with db() as inner:
                assert inner.execute("SELECT value FROM engine_state WHERE key=?", (marker,)).fetchone() is None
            assert outer.execute("SELECT value FROM engine_state WHERE key=?", (marker,)).fetchone()[0] == "outer"
            raise RuntimeError("synthetic_outer_rollback")
    except RuntimeError as exc:
        assert str(exc) == "synthetic_outer_rollback"
    with db() as conn:
        assert conn.execute("SELECT value FROM engine_state WHERE key=?", (marker,)).fetchone() is None
    print("POSTGRES_CI_NESTED_SCOPE_ISOLATION_OK")


def _exercise_advertising_reconciliation_backlog() -> None:
    from services import growth_apply_gateway as gateway
    key = "synthetic-reconciliation-" + uuid.uuid4().hex
    before = gateway.apply_gateway_snapshot()["execution_counts"]
    with db() as conn:
        params = (key, "campaign_pause", "yandex_direct", "1")
        oldest = conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,
                payload_json,policy_json,status,mode,dispatch_allowed,requested_by,requested_at)
                VALUES(?,?,?,?,'{}','{}','approved','approval_only',0,101,'2026-12-01T10:00:00+00:00') RETURNING id""", params).fetchone()[0]
        conn.execute("""INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,evidence_json,claimed_at)
                VALUES(?,102,?,'unknown','{}','2026-12-01T10:00:00+00:00')""", (oldest, key))
        for number in range(101):
            conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,
                    payload_json,policy_json,status,mode,dispatch_allowed,requested_by,requested_at)
                    VALUES(?, 'campaign_pause', 'yandex_direct', ?,'{}','{}','approved','approval_only',0,101,'2026-12-01T10:00:00+00:00')""",
                         (f"{key}-{number}", str(number+2)))
    current = gateway.apply_gateway_snapshot(limit=100)
    assert oldest not in {row["id"] for row in current["latest"]}
    assert current["execution_counts"]["unknown"] == before.get("unknown", 0) + 1
    assert any(row["id"] == oldest and row["execution_status"] == "unknown" for row in current["reconciliation"])
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='verified' WHERE request_id=? AND target_key=?", (oldest,key))
    after = gateway.apply_gateway_snapshot(limit=100)
    assert after["execution_counts"].get("unknown",0) == before.get("unknown",0)
    assert oldest not in {row["id"] for row in after["reconciliation"]}
    print("POSTGRES_CI_ADVERTISING_RECONCILIATION_BACKLOG_OK")


def _exercise_weekly_budget_observation_identity() -> None:
    from datetime import datetime, timezone
    from services import growth_budget_reservations as budget
    account = "ci-budget-identity-" + uuid.uuid4().hex
    token = "synthetic-budget-token"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    args = dict(account=account, observed_at=now, confirmed_expenses_minor=400000,
                active_commitments_minor=50000, digest="a"*64, proposed_commitments_minor=50000)
    env = {"GROWTH_YANDEX_CLIENT_LOGIN": account, "GROWTH_YANDEX_TOKEN": token,
           "GROWTH_YANDEX_TOKEN_SCOPE": "direct:api", "GROWTH_YANDEX_OAUTH_TOKEN_FILE": ""}
    with patch.dict(os.environ, env), patch("requests.post", side_effect=AssertionError("projection must not use provider network")):
        budget.record_weekly_observation(**args)
        historic = budget.read_budget_admin_snapshot()
        assert historic["observation_scope"] == "UNSEALED_HISTORICAL" and historic["available_minor"] is None
        budget.record_weekly_observation(**args, credential_digest=budget.budget_credential_digest(account, token))
        current = budget.read_budget_admin_snapshot()
        assert current["observation_scope"] == "CURRENT_BINDING" and current["available_minor"] == 50000
        assert current["thresholds"]["spent_band"] == 80 and current["thresholds"]["allocated_band"] == 90
        with patch.dict(os.environ, {"GROWTH_YANDEX_TOKEN": "rotated-synthetic-token"}):
            stale = budget.read_budget_admin_snapshot()
            assert stale["observation_scope"] == "CREDENTIAL_CHANGED" and stale["available_minor"] is None
            assert stale["thresholds"]["spent_band"] is None
    with db() as conn:
        conn.execute("DELETE FROM growth_budget_weekly_observation WHERE id=1 AND account_digest=?", (budget.account_digest(account),))
    print("POSTGRES_CI_WEEKLY_BUDGET_CREDENTIAL_BINDING_OK")


def _exercise_weekly_budget_warning_notifications() -> None:
    """Fresh PG fixture, all three private routes and the existing one-shot pool."""
    from datetime import datetime, timedelta, timezone
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services import growth_budget_notifications as notices, growth_budget_reservations as budget, growth_yandex_balance as balance
    from services.growth_funding_notification_preference import read_notification_preference
    from services.messenger import admin_growth_budget, delivery_pool, funding_warning_delivery
    from services.messenger.entrypoints import register_user_entry

    actor = 880021
    account = "ci-budget-warning-" + uuid.uuid4().hex
    local = datetime.now(timezone.utc).astimezone(balance.ZoneInfo("Europe/Moscow"))
    clock = [(local-timedelta(days=local.weekday())).replace(hour=10,minute=0,second=0,microsecond=0).astimezone(timezone.utc)]
    calls = []
    spend = ["4000.00"]
    def post(url, *, json, **kwargs):
        assert not kwargs["allow_redirects"]
        if url.endswith("/live/v4/json/"):
            calls.append("identity")
            assert json["param"] == {"Action":"Get","SelectionCriteria":{"Logins":[account]}}
            raw = __import__("json").dumps({"data":{"Accounts":[{"AccountID":987,"Login":account,"Amount":450,"Currency":"RUB"}]}}).encode()
            return SimpleNamespace(status_code=200,iter_content=lambda **_:[raw],close=lambda:None)
        assert kwargs["headers"]["Client-Login"] == account
        if url.endswith("/campaigns"):
            calls.append("inventory")
            assert json["method"] == "get" and json["params"]["Page"] == {"Limit":51}
            return SimpleNamespace(status_code=200,json=lambda:{"result":{"Campaigns":[{"Id":765,"Currency":"RUB","State":"ARCHIVED","Status":"ACCEPTED","Type":"UNIFIED_CAMPAIGN","TimeZone":"Europe/Moscow"}]}})
        assert url.endswith("/reports") and json["params"]["IncludeVAT"] == "YES"
        calls.append("weekly")
        return SimpleNamespace(status_code=200,content=("CampaignId\tImpressions\tClicks\tCost\n765\t1\t1\t"+spend[0]).encode())

    with TemporaryDirectory(prefix="metro-budget-warning-ci-") as temp:
        token=Path(temp)/"oauth.json"
        token.write_text(json.dumps({"access_token":"synthetic-budget-warning-ci","token_type":"bearer","scope":"direct:api","expires_at":(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}))
        token.chmod(0o600)
        env={"GROWTH_YANDEX_CLIENT_LOGIN":account,"GROWTH_YANDEX_OAUTH_TOKEN_FILE":str(token),"GROWTH_YANDEX_CAMPAIGN_IDS":"765",
             "GROWTH_BUDGET_WARNING_DELIVERY_ENABLED":"1","GROWTH_BUDGET_WARNING_MONITOR_ENABLED":"1",
             "GROWTH_FUNDING_WARNING_DELIVERY_ENABLED":"0","GROWTH_FUNDING_MONITOR_ENABLED":"0"}
        with patch.dict(os.environ,env), patch("services.admin.is_platform_admin",side_effect=lambda uid:uid==actor),              patch("handlers.admin.is_platform_admin",side_effect=lambda uid:uid==actor),              patch("services.growth_autopilot._require_provider_report",side_effect=lambda uid:uid==actor),              patch("services.growth_apply_gateway.require_campaign_operator"),              patch("services.growth_apply_gateway.verified_managed_campaign_ids",return_value=frozenset()),              patch.object(balance,"_now",side_effect=lambda:clock[0]),patch.object(balance.requests,"post",side_effect=post):
            register_user_entry(actor,platform="telegram",external_user_id=str(actor))
            assert balance.probe_direct_balance(actor)["state"] == "OBSERVED"
            assert notices.run_scheduled_budget_warning() == "NOT_AUTHORIZED"
            for version, (platform, band, amount) in enumerate((("telegram",80,"4000.00"),("vk",90,"4500.00"),("max",100,"5000.00"))):
                external=actor+version
                if platform != "telegram":
                    bridge=issue_bridge_token(actor,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(actor))
                    register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+bridge)
                spend[0]=amount
                tag=notices.read_preference(actor)["account_tag"]
                text=f"/adfunding budget-notify on {version} {tag}"
                if platform=="telegram":
                    answer=AsyncMock()
                    message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor,type="private"),from_user=User(id=actor,is_bot=False,first_name="fixture"),text=text)
                    with patch.object(Message,"answer",answer):
                        asyncio.run(ad_funding_cmd(message))
                    assert answer.await_count
                else:
                    payload=({"object":{"message":{"id":4,"from_id":external,"peer_id":external,"text":text}}} if platform=="vk"
                             else {"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":text,"mid":"fixture.4"}}})
                    resolved,pages=admin_growth_budget.handle_native_budget_command(platform=platform,payload=payload,
                        extracted={"external_user_id":str(external)},text=text)
                    assert resolved==actor and "активно" in "\n".join(page.text for page in pages)
                assert notices.read_preference(actor)["platform"]==platform and not read_notification_preference(actor)["consent_saved"]
                before=calls.count("weekly")
                with ThreadPoolExecutor(max_workers=2) as pool:
                    assert sorted(pool.map(lambda _:notices.run_scheduled_budget_warning(),(1,2)))==["ALREADY_CHECKED","RECORDED"]
                assert calls.count("weekly")==before+1
                receipt=(42 if platform=="vk" else {"recipient":{"chat_type":"dialog","user_id":external},"body":{"mid":"synthetic-mid"}}
                         if platform=="max" else SimpleNamespace(message_id=42,chat=SimpleNamespace(type="private",id=external)))
                sender=SimpleNamespace(send_text=AsyncMock(return_value=receipt))
                for _ in range(2):
                    item=delivery_pool.claim_stream_head(platform=platform)
                    assert item is not None and item.event_key.startswith("budget-warning:") and item.attempts==1
                    assert asyncio.run(funding_warning_delivery.deliver(item,sender))
                    assert not asyncio.run(funding_warning_delivery.deliver(item,sender))
                assert sender.send_text.await_count==2 and all(f"{band}%" in call.args[1] and call.args[0]==str(external) for call in sender.send_text.await_args_list)
                assert delivery_pool.claim_stream_head(platform=platform) is None
                clock[0]+=timedelta(hours=1)
            with db() as conn:
                assert conn.execute("SELECT count(*) FROM growth_budget_warning_evidence WHERE actor_id=? AND dispatch_state='ACCEPTED'",(actor,)).fetchone()[0]==6
                assert conn.execute("SELECT count(*) FROM growth_funding_warning_evidence WHERE actor_id=?",(actor,)).fetchone()[0]==0
    # The canonical smoke's following tests use another cabinet. Remove only
    # this synthetic current observation, preserving the consent/evidence audit.
    with db() as conn:
        conn.execute("DELETE FROM growth_budget_weekly_observation WHERE id=1 AND account_digest=?",(budget.account_digest(account),))
    print("POSTGRES_CI_BUDGET_WARNING_NATIVE_ONE_SHOT_OK")


def _exercise_growth_activity_observation() -> None:
    """Real PostgreSQL canonical event IDs and synthetic-probe exclusion."""
    from services import growth_autopilot as growth
    from services.probe_ledger import SYNTHETIC_USER_ID_MIN
    stamp = f"2099-12-01T10:00:00.{uuid.uuid4().int % 1000000:06d}+00:00"
    actor = 9000000000 + uuid.uuid4().int % 1000000000
    meta = json.dumps({"source":"vk", "campaign":"isolated-ci", "creative":"fixture"})
    event_ids, demo_ids = [], []
    prior_demo_id, previous_stamp = None, None
    try:
        with db() as conn:
            for uid in (actor, SYNTHETIC_USER_ID_MIN):
                event_ids.append(conn.execute("INSERT INTO events(name,user_id,meta,created_at) VALUES(?,?,?,?) RETURNING id", ("funnel_start_command",uid,meta,stamp)).fetchone()[0])
                demo_ids.append(conn.execute("INSERT INTO demo_events(user_id,kind,message_id,sent_at_utc,ack_at_utc) VALUES(?,?,?,?,?) RETURNING id", (uid,"morning",1,stamp,stamp)).fetchone()[0])
            event_ids.append(conn.execute("INSERT INTO events(name,user_id,meta,created_at) VALUES(?,?,?,?) RETURNING id", ("ad_click_redirect",0,meta,stamp)).fetchone()[0])
            previous_stamp = "2099-11-30" + stamp[10:]
            prior_demo_id = conn.execute("INSERT INTO demo_events(user_id,kind,message_id,sent_at_utc,ack_at_utc) VALUES(?,?,?,?,?) RETURNING id",
                                        (actor+1,"morning",1,previous_stamp,stamp)).fetchone()[0]
        with patch.object(growth,"_period_start",return_value=stamp):
            events = growth._event_counts("today")
            demo = growth._demo_counts("today")
            creatives = growth._creative_event_rows("today")
            assert events["funnel_start_command"] == events["ad_click_redirect"] == 1, events
            assert demo == {"sent_users":1,"sent_total":1,"ack_users":2,"ack_total":2}, demo
            assert creatives is not None and [row["name"] for row in creatives] == ["ad_click_redirect","funnel_start_command"]
    finally:
        with db() as conn:
            for rowid in event_ids:
                conn.execute("DELETE FROM events WHERE id=? AND created_at=?", (rowid,stamp))
            for rowid in demo_ids:
                conn.execute("DELETE FROM demo_events WHERE id=? AND sent_at_utc=?", (rowid,stamp))
            if prior_demo_id is not None:
                conn.execute("DELETE FROM demo_events WHERE id=? AND sent_at_utc=?", (prior_demo_id,previous_stamp))
    print("POSTGRES_CI_GROWTH_ACTIVITY_OBSERVATION_OK")


def _exercise_commercial_report_probe_exclusion() -> None:
    """Real PostgreSQL: reserved actor exclusion and independent demo event clocks."""
    from services.demo_analytics import demo_summary_for_range, demo_user_breakdown, ordered_demo_evidence
    from services.funnel_analytics import conversion_report
    from services.trial_analytics import trial_conversion_summary, trial_outcome_summary
    from services.probe_ledger import SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX

    start, end = "2099-12-10T10:00:00+00:00", "2099-12-10T10:08:00+00:00"
    actors = (8100000000 + uuid.uuid4().int % 1000000000, SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX, 0)
    event_ids, demo_ids, grants, mood_ids = [], [], [], []
    try:
        with db() as conn:
            for uid in actors:
                for minute, name in enumerate(("demo_sent", "demo_ack", "view_tariffs", "payment_started")):
                    stamp = f"2099-12-10T10:0{minute}:00+00:00"
                    event_ids.append(conn.execute("INSERT INTO events(user_id,name,meta,created_at) VALUES(?,?,?,?) RETURNING id",
                                                  (uid, name, "{}", stamp)).fetchone()[0])
                mood_ids.append(conn.execute("""INSERT INTO mood_sessions(user_id,kind,source,day,pre_score,post_score,created_at_utc,updated_at_utc)
                    VALUES(?,?,?,?,?,?,?,?) RETURNING id""", (uid,"work","demo","2099-12-10",0,3,start,"2099-12-10T10:02:00+00:00")).fetchone()[0])
                grant = "isolated-report-" + uuid.uuid4().hex
                conn.execute("""INSERT INTO payment_token_grants(provider,provider_payment_id,user_id,package_id,tokens_granted,ledger_id,created_at)
                    VALUES(?,?,?,?,?,?,?)""", ("yookassa", grant, uid, "practice_60", 60, None, "2099-12-10T10:05:00+00:00"))
                grants.append(grant)
                for kind, sent, ack, delay, duration in (
                    ("work", "2099-12-10T09:59:00+00:00", "2099-12-10T10:01:00+00:00", 120, 71),
                    ("home", "2099-12-10T10:02:00+00:00", "2099-12-10T10:09:00+00:00", 420, 83),
                ):
                    demo_ids.append(conn.execute("""INSERT INTO demo_events(user_id,kind,message_id,sent_at_utc,ack_at_utc,ack_delay_sec,voice_duration_sec)
                        VALUES(?,?,?,?,?,?,?) RETURNING id""", (uid,kind,uuid.uuid4().int % 1000000000,sent,ack,delay,duration)).fetchone()[0])
        report = conversion_report(start, end)
        assert [row["users"] for row in report["money_chain"]] == [1, 1, 1, 1, 1], report["money_chain"]
        assert report["paid_users"] == report["strict_paid_users"] == 1
        assert demo_summary_for_range(start, end) == dict(uniq_users=1,sent_work=0,sent_home=1,ack_work=1,ack_home=0,duration_sum_sec=83)
        assert ordered_demo_evidence(start,end) == dict(first_delivered=0,first_confirmed=1,second_delivered=1,second_confirmed=0)
        top = demo_user_breakdown(100)
        assert all(row["user_id"] not in actors[1:] for row in top)
        conv = trial_conversion_summary()
        assert conv["demo_users"] == conv["paid_users"] == conv["outcome_users"] == 1, conv
        assert trial_outcome_summary()["total_sessions"] == 1
        row = next(row for row in top if row["user_id"] == actors[0])
        assert row["dur_sec"] == 154 and row["avg_ack_delay_sec"] == 270
    finally:
        with db() as conn:
            for rowid in event_ids:
                conn.execute("DELETE FROM events WHERE id=?", (rowid,))
            for rowid in demo_ids:
                conn.execute("DELETE FROM demo_events WHERE id=?", (rowid,))
            for rowid in mood_ids:
                conn.execute("DELETE FROM mood_sessions WHERE id=?", (rowid,))
            for grant in grants:
                conn.execute("DELETE FROM payment_token_grants WHERE provider=? AND provider_payment_id=?", ("yookassa", grant))
    print("POSTGRES_CI_COMMERCIAL_REPORT_PROBE_EXCLUSION_OK")


async def _exercise_private_commercial_entry_journey() -> None:
    """Actual TG/VK/MAX direct handlers and canonical PostgreSQL attribution."""
    import re
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from handlers import start
    from runtime import messenger_ingress as ingress, messenger_payloads as envelopes
    from services.admin_ad_links import create_ad_link
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    from services.messenger import delivery_outbox, reply_dispatcher
    from services.payments import subscription

    campaign = "pg-private-entry-" + uuid.uuid4().hex[:12]
    link = create_ad_link("organic", campaign=campaign, creative="native")
    marker = "acq_" + link["payload"]
    accounts = []
    route_id = "pg-private-" + uuid.uuid4().hex[:12]

    def native(platform, external, payload, step):
        extract = envelopes.extract_vk_message if platform == "vk" else envelopes.extract_max_message
        extracted = extract(payload)
        assert extracted and extracted["private_entry"] is True, (platform, step)
        key = f"{route_id}-{platform}-{step}"
        processed, uid, _ = ingress._process_and_persist(
            platform=platform, event_key=key, payload=payload, extracted=extracted,
            normalized_text=ingress._entry_start_text(extracted["text"]), event_type="message")
        assert processed
        with db() as conn:
            raw = conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",
                               (platform, key)).fetchone()[0]
        return uid, raw

    def native_message(platform, external, text, *, group=False, back=False):
        if platform == "vk":
            msg = {"from_id": external, "peer_id": 2000001000 if group else external, "text": text}
            if back:
                msg["payload"] = {"command":"start"}
            return {"object": {"message": msg}}
        body = {"text": text}
        if back:
            body["payload"] = {"command":"start"}
        return {"message": {"sender":{"user_id":external}, "recipient":{"chat_type":"chat" if group else "dialog"}, "body":body}}

    # Telegram real /start and tariff callback, ordinary menu navigation.
    external = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
    user = SimpleNamespace(id=external, is_bot=False, username=None, first_name=None, full_name=None)
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=external), from_user=user,
                              text="/start "+marker, answer=AsyncMock())
    from datetime import datetime, timezone
    from aiogram.types import Chat, Message, User

    tariff_message = Message(
        message_id=1, date=datetime.now(timezone.utc),
        chat=Chat(id=external, type="private"),
        from_user=User(id=external, is_bot=False, first_name="Synthetic"),
        text="Тарифы",
    )

    async def edit_tariff_text(text, **kwargs):
        assert "Выберите пакет практик" in text
        return tariff_message

    with patch.object(start, "_open_main_menu_fail_open", AsyncMock()), patch.object(Message, "edit_text", new=AsyncMock(side_effect=edit_tariff_text)):
        await start.start_cmd(message)
        token = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", message.answer.await_args.args[0]).group(1)
        message.text = "/start "+token
        message.chat = SimpleNamespace(type="group", id=-100)
        await start.start_cmd(message)
        message.chat = SimpleNamespace(type="private", id=external)
        await start.start_cmd(message)
        assert "включён" in message.answer.await_args.args[0]
        message.text = "меню"
        await start.safe_start_text_fallback(message)
        await subscription.sub_menu(SimpleNamespace(message=tariff_message, from_user=tariff_message.from_user))
    accounts.append((external, "telegram"))

    for platform in ("vk", "max"):
        external = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
        # The provider's actual private native-link shapes, not a website chooser.
        if platform == "vk":
            payload = {"object":{"message":{"from_id":external,"peer_id":external,"text":"Начать",
                                                    "ref":marker,"ref_source":"metrotherapy"}}}
        else:
            payload = {"update_type":"bot_started","user":{"user_id":external},"chat_id":external+1,"payload":marker}
        uid, raw = native(platform, external, payload, "entry")
        token = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", raw).group(1)
        extract = envelopes.extract_vk_message if platform == "vk" else envelopes.extract_max_message
        assert extract(native_message(platform, external, "/start "+token, group=True)) is None
        same, _ = native(platform, external, native_message(platform,external,"/start "+token),"confirm")
        assert same == uid
        native(platform, external, native_message(platform,external,"demo_work"),"demo")
        native(platform, external, native_message(platform,external,"⬅️ Назад",back=True),"back")
        same, raw = native(platform, external, native_message(platform,external,"pay"),"tariff")
        assert same == uid
        # Only the external messenger reply is replaced. Existing transport
        # owner emits canonical tariff evidence after the success receipt.
        response = 99 if platform == "vk" else {"body":{"mid":"pg-private-fixture"}}
        sender = SimpleNamespace(send_text=AsyncMock(return_value=response))
        with patch.object(reply_dispatcher, "VkBotSender", return_value=sender), patch.object(reply_dispatcher,"MaxBotSender",return_value=sender):
            await reply_dispatcher.send_reply_bundle(platform, str(external), uid, delivery_outbox.deserialize_replies(raw))
        accounts.append((uid, platform))

    for _ in range(20):
        result = run_event_conversion_bridge_once(batch_size=500)
        assert not result.error
        if not result.processed:
            break
    with db() as conn:
        for uid, platform in accounts:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'", (uid,)).fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='growth_direct_consent'", (uid,)).fetchone()[0] == 1
            row = conn.execute("SELECT attribution_json,dispatch_allowed FROM growth_conversion_outbox "
                               "WHERE user_id=? AND conversion_type='tariff_open'", (uid,)).fetchone()
            assert row and json.loads(row["attribution_json"])["campaign"] == campaign and row["dispatch_allowed"] == 0, platform
    from services import sales_desk
    from services.growth_click_tracking import withdraw_local_measurement

    sales_desk.sync_sales_leads(limit=20000)
    with db() as conn:
        for uid, platform in accounts:
            row = conn.execute("SELECT id,source,campaign FROM sales_leads WHERE user_id=?", (uid,)).fetchone()
            assert row and row["source"] == "organic" and row["campaign"] == campaign, platform
            lead_id = row["id"]
            assert sales_desk.get_lead(lead_id)["source"] == "organic"
            # Revoke from another account channel and read before the next sync.
            withdraw_local_measurement(uid, platform="max" if platform != "max" else "telegram")
            assert sales_desk.get_lead(lead_id)["source"] == "unknown"
            assert not sales_desk.get_lead(lead_id)["campaign"]
    sales_desk.sync_sales_leads(limit=20000)
    with db() as conn:
        for uid, platform in accounts:
            assert conn.execute("SELECT source FROM sales_leads WHERE user_id=?", (uid,)).fetchone()[0] == "unknown", platform
    print("POSTGRES_CI_PRIVATE_DIRECT_ENTRY_MENU_ATTRIBUTION_OK")
    print("POSTGRES_CI_SALES_ENTRY_CURRENT_CONSENT_OK")



def _exercise_conversion_sources_readiness() -> None:
    """Synthetic verified payments in both native entry lanes; no provider calls."""
    import re
    from datetime import datetime, timedelta, timezone

    from services import admin
    from services.admin_ad_links import create_ad_link
    from services.growth_click_tracking import (
        handle_direct_measurement_entry, issue_measurement_ticket,
        redeem_measurement_ticket, withdraw_local_measurement,
    )
    from services.growth_conversion_hub import external_conversion_readiness
    from services.growth_conversion_runtime_report import build_owner_conversion_hub_report
    from services.messenger.entrypoints import register_user_entry
    from services.payments import verified_reconciliation

    before = external_conversion_readiness("all")
    assert before["complete"]
    created = datetime.now(timezone.utc).replace(microsecond=0)
    expected: dict[str, dict[str, int]] = {}
    accounts = []
    with patch.dict(os.environ, {"GROWTH_CLICK_BASE_URL": "https://local-fixture.invalid"}):
        for lane in ("direct", "chooser"):
            for channel, source in (("telegram", "yandex_direct"), ("vk", "vk_ads"), ("max", "organic")):
                fixture = f"pg-sources-{uuid.uuid4().hex}"
                link = create_ad_link(source, campaign=fixture, creative="one")
                external = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
                uid = register_user_entry(external, platform=channel, external_user_id=str(external)).user_id
                if lane == "direct":
                    prompt = handle_direct_measurement_entry(uid, platform=channel, payload="acq_"+link["payload"])
                    token = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", prompt).group(1)
                    assert "включён" in handle_direct_measurement_entry(uid, platform=channel, payload=token)
                else:
                    ticket = issue_measurement_ticket(link["payload"], platform=channel)
                    assert ticket and redeem_measurement_ticket(uid, platform=channel, token=ticket)
                # Same canonical chronology as real issued quotes; the fixed
                # fixture times avoid same-second attribution ambiguity.
                with db() as conn:
                    receipt = conn.execute("SELECT correlation_id FROM events WHERE user_id=? "
                                           "AND name='funnel_start_command' AND correlation_id IS NOT NULL", (uid,)).fetchone()[0]
                    conn.execute("UPDATE events SET created_at=? WHERE user_id=? "
                                 "AND name='funnel_start_command' AND correlation_id IS NULL",
                                 ((created-timedelta(seconds=15)).isoformat(), uid))
                    conn.execute("UPDATE events SET created_at=? WHERE correlation_id=?",
                                 ((created-timedelta(seconds=10)).isoformat(), receipt))
                quote = CheckoutQuote(fixture, uid, "practice_start_7", 12300, "RUB", channel, "")
                assert reserve_checkout_quote(quote)
                provider = {"id": fixture+"-paid", "status":"succeeded", "paid":True,
                            "amount":{"value":"123.00","currency":"RUB"},
                            "metadata":{"quote_version":QUOTE_VERSION,"intent_id":quote.intent_id,"kind":"tokens",
                                        "user_id":str(uid),"external_user_id":str(uid),
                                        "package_id":quote.package_id,"source":channel}}
                assert bind_checkout_payment(quote, provider)
                with db() as conn:
                    conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                                 ((created-timedelta(seconds=5)).isoformat(), quote.intent_id))
                with patch.object(verified_reconciliation, "verify_yookassa_webhook_with_provider", return_value=provider):
                    paid = verified_reconciliation.record_verified_yookassa_webhook({"event":"payment.succeeded","object":provider})
                assert paid.ok and paid.side_effects_done
                key = f"{lane}:{channel}"
                expected.setdefault(source,{})[key] = before["sources"].get(source,{}).get("lanes",{}).get(key,0)+1
                accounts.append((uid, source, key))

    result = external_conversion_readiness("all")
    assert result["complete"] and result["dispatch_allowed"] is False
    assert result["counts"].get("verified_local_only",0) == before["counts"].get("verified_local_only",0)+6
    for source, lanes in expected.items():
        for key, n in lanes.items():
            assert result["sources"][source]["lanes"][key] == n, (source,key)

    # Revocation in a second channel removes the current source proof only,
    # never the purchase, and the passive report cannot call an ad API.
    uid, source, key = accounts[-1]
    withdraw_local_measurement(uid,platform="telegram")
    after = external_conversion_readiness("all")
    assert after["sources"].get(source,{}).get("lanes",{}).get(key,0) == expected[source][key]-1
    assert after["counts"].get("local_withdrawn",0) == result["counts"].get("local_withdrawn",0)+1
    actor = 8_000_000_000+uuid.uuid4().int % 1_000_000_000
    with patch.object(admin, "ADMIN_IDS", [actor]), patch.dict(os.environ, {
            "GROWTH_YANDEX_TOKEN":"private-fixture-token",
            "GROWTH_YANDEX_CLIENT_LOGIN":"private-fixture-account",
            "GROWTH_YANDEX_OAUTH_TOKEN_FILE":"",
            "GROWTH_METRIKA_ENABLED":"1","GROWTH_METRIKA_COUNTER_ID":"198765432",
            "GROWTH_METRIKA_OAUTH_TOKEN":"private-metrika-token",
            "GROWTH_VK_ADS_ENABLED":"1","GROWTH_VK_ADS_ACCESS_TOKEN":"private-vk-token",
            "GROWTH_VK_ADS_ACCOUNT_ID":"private-vk-account","GROWTH_VK_ADS_OAUTH_TOKEN_FILE":"",
    }), patch("requests.get",side_effect=AssertionError("external read")), patch("requests.post",side_effect=AssertionError("external read/write")):
        report = build_owner_conversion_hub_report("all", staff_id=actor)
    assert "Подключения для конверсий · только локальная конфигурация" in report
    assert "Источники зарегистрированных ссылок" in report
    assert "private-fixture" not in report and "private-vk" not in report and "198765432" not in report
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0 OR target_provider<>'none'").fetchone()[0] == 0
    print("POSTGRES_CI_SOURCE_CONVERSION_READINESS_OK")


def _exercise_native_gift_claim_actor_and_reset() -> None:
    """Synthetic gift only: the real PostgreSQL admission locks identity and reset together."""
    import sqlite3
    from services import events
    from services.accounts.identity import lock_verified_account_identity, link_channel_to_account
    from services.gift_claims import create_gift_checkout_token, mark_gift_paid, claim_gift_token
    from services.messenger.entrypoints import register_user_entry

    base = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
    buyer = register_user_entry(base, platform="telegram", external_user_id=str(base)).user_id
    package = "practice_start_7"

    def new_paid_fixture() -> str:
        token = create_gift_checkout_token(buyer_user_id=buyer, package_id=package)
        mark_gift_paid(gift_token=token, buyer_user_id=buyer, package_id=package,
                       provider="telegram_stars", provider_payment_id="pg-synthetic-gift-"+uuid.uuid4().hex,
                       source_platform="telegram")
        return token

    def assert_unclaimed(token: str) -> None:
        with db() as conn:
            row = conn.execute("SELECT status,recipient_user_id FROM gift_claims WHERE gift_token=?", (token,)).fetchone()
            assert row[0] == "paid" and row[1] is None
            assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE provider='gift_claim' AND provider_payment_id=?",
                                (token,)).fetchone()[0] == 0

    for offset, platform in enumerate(("telegram", "vk", "max"), 1):
        raw = base + offset
        uid = register_user_entry(raw, platform=platform, external_user_id=str(raw)).user_id
        with db() as conn:
            assert not lock_verified_account_identity(conn, account_id=uid, platform=platform, external_user_id=str(raw))
            assert lock_verified_account_identity(conn, account_id=uid, platform=platform, external_user_id=str(raw),
                                                  allow_ordinary=True)
        token = new_paid_fixture()
        original = events.log_runtime_event

        def fail_after_write(*args, **kwargs):
            original(*args, **kwargs)
            raise sqlite3.OperationalError("synthetic event failure")

        with patch.object(events, "log_runtime_event", side_effect=fail_after_write):
            retry = claim_gift_token(gift_token=token, recipient_user_id=uid, platform=platform,
                                     recipient_external_user_id=str(raw))
            assert not retry.ok and retry.status == "entry_retry"
        assert_unclaimed(token)
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'",
                                (uid,)).fetchone()[0] == 0
        for expected in ("claimed", "already_claimed"):
            claim = claim_gift_token(gift_token=token, recipient_user_id=uid, platform=platform,
                                     recipient_external_user_id=str(raw))
            assert claim.ok and claim.status == expected
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE provider='gift_claim' AND provider_payment_id=? AND user_id=?",
                                (token,uid)).fetchone()[0] == 1
            reset = conn.execute("SELECT source,meta FROM events WHERE user_id=? AND name='funnel_start_command' ORDER BY id DESC LIMIT 1",
                                 (uid,)).fetchone()
            assert reset[0] == platform and json.loads(reset[1]) == {"platform": platform, "measurement_declined": True}
    for offset, platform in enumerate(("vk", "max"), 4):
        raw = base + offset
        bridge = issue_bridge_token(buyer, target_platform=platform, created_from_platform="telegram",
                                    created_from_external_user_id=str(base))
        assert register_user_entry(raw, platform=platform, external_user_id=str(raw), start_payload="bridge_"+bridge).user_id == buyer
        token = new_paid_fixture()
        with db() as conn:
            conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform=?",
                         (buyer,platform))
        result = claim_gift_token(gift_token=token, recipient_user_id=buyer, platform=platform,
                                  recipient_external_user_id=str(raw))
        assert not result.ok and result.status == "recipient_unverified"
        assert_unclaimed(token)
        foreign = register_user_entry(raw+500, platform="telegram", external_user_id=str(raw+500)).user_id
        link_channel_to_account(foreign, platform, str(raw), verified=True, replace_existing=True)
        result = claim_gift_token(gift_token=token, recipient_user_id=buyer, platform=platform,
                                  recipient_external_user_id=str(raw))
        assert not result.ok and result.status == "recipient_unverified"
        assert_unclaimed(token)
        assert claim_gift_token(gift_token=token, recipient_user_id=foreign, platform=platform,
                                recipient_external_user_id=str(raw)).ok
    print("POSTGRES_CI_NATIVE_PRIVATE_GIFT_ADMISSION_RESET_OK")


def _exercise_legacy_duration_gift() -> None:
    import sqlite3
    from services import subscription
    from services.gifts import legacy_gift_for_private_actor
    from services.messenger.entrypoints import register_user_entry

    base = 985000000 + int(uuid.uuid4().hex[:5], 16)
    actor = register_user_entry(base, platform="telegram", external_user_id=str(base)).user_id
    owner = register_user_entry(base+1, platform="vk", external_user_id=str(base+1)).user_id
    with db() as conn:
        conn.execute("UPDATE account_channel_identities SET account_id=?,verified_at=? WHERE platform='telegram' AND external_user_id=?",
                     (owner, "2026-01-01T00:00:00+00:00", str(base)))
    code = uuid.uuid4().hex[:18]
    with db() as conn:
        conn.execute("INSERT INTO gift_codes(code,scope,days,created_by,created_at,paid,status) VALUES(?,?,?,?,?,?,?)",
                     (code, "both", 5, owner, "2026-01-01T00:00:00+00:00", 1, "created"))
    from services.migrations.postgres_legacy_gift_identity_width_v1 import GIFT_REFERENCES
    with db() as conn:
        refs = conn.execute("SELECT column_name,data_type FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='gift_codes'").fetchall()
        types = {row["column_name"]: row["data_type"] for row in refs}
        assert all(types[column] == "bigint" for column in GIFT_REFERENCES["gift_codes"])
    original = subscription.grant_tx

    def fail_after_grant(*args, **kwargs):
        original(*args, **kwargs)
        raise sqlite3.OperationalError("synthetic grant failure")

    with patch.dict(os.environ, {"TOKEN_ENFORCEMENT_MODE": "off"}):
        subscription.grant(owner, "both", 2)
        with patch.object(subscription, "grant_tx", side_effect=fail_after_grant):
            assert not legacy_gift_for_private_actor(code, base, activate=True).ok
        with db() as conn:
            assert conn.execute("SELECT status FROM gift_codes WHERE code=?", (code,)).fetchone()[0] == "created"
            row = conn.execute("SELECT total_morning,total_evening FROM subscriptions WHERE user_id=?", (owner,)).fetchone()
            assert (row[0], row[1]) == (2, 2)
        barrier = Barrier(4)

        def redeem(_index):
            barrier.wait(timeout=10)
            return legacy_gift_for_private_actor(code, base, activate=True)

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert all(result.ok for result in pool.map(redeem, range(4)))
        with db() as conn:
            row = conn.execute("SELECT total_morning,total_evening FROM subscriptions WHERE user_id=?", (owner,)).fetchone()
            assert (row[0], row[1]) == (7, 7)
            assert conn.execute("SELECT COUNT(*) FROM subscriptions WHERE user_id=?", (actor,)).fetchone()[0] == 0
            row = conn.execute("SELECT status,redeemed_by FROM gift_codes WHERE code=?", (code,)).fetchone()
            assert (row[0], row[1]) == ("activated", owner)
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='gift_accepted'", (owner,)).fetchone()[0] == 1
    print("POSTGRES_CI_LEGACY_DURATION_GIFT_ATOMIC_OWNER_OK")



def _exercise_sales_desk_net_receipt_readback() -> None:
    """Ordinary isolated commercial lifecycle; no external provider operation."""
    from services import sales_desk
    from services.events import log_event
    from services.payments import reconciliation
    from services.payments.yookassa_refunds import record_yookassa_refund
    from unittest.mock import patch

    suffix = uuid.uuid4().hex
    buyer = 8_000_000_000 + uuid.uuid4().int % 1_000_000_000
    sku = "practice_start_7"
    price = current_price(sku).rub
    payment_id = "sales-desk-net-" + suffix
    log_event(buyer, "sub_menu_open")
    sales_desk.sync_sales_leads(limit=20000)
    with db() as conn:
        lead_id = conn.execute("SELECT id FROM sales_leads WHERE user_id=?", (buyer,)).fetchone()[0]
    assert sales_desk.get_lead(lead_id)["stage"] == "qualified"
    event = {"event": "payment.succeeded", "object": {
        "id": payment_id, "status": "succeeded", "amount": {"value": f"{price}.00", "currency": "RUB"},
        "metadata": {"project": "metrotherapy", "kind": "tokens", "user_id": str(buyer),
                     "external_user_id": str(buyer), "source": "telegram", "package_id": sku},
    }}
    with patch.object(reconciliation, "grant_tokens_for_payment", side_effect=RuntimeError("local grant temporarily unavailable")):
        assert not record_yookassa_webhook(event).side_effects_done
    sales_desk.sync_sales_leads(limit=20000)
    pending = sales_desk.get_lead(lead_id)
    assert pending["stage"] == "qualified" and pending["revenue_minor"] is None
    assert pending["verified_purchases"] == 0 and not pending["revenue_evidence_complete"]
    assert record_yookassa_webhook(event).side_effects_done
    sales_desk.sync_sales_leads(limit=20000)
    paid = sales_desk.get_lead(lead_id)
    assert paid["stage"] == "won" and paid["verified_purchases"] == 1
    assert paid["revenue_by_currency"] == {"RUB": price * 100} and paid["revenue_evidence_complete"]

    stars_price = telegram_stars_price(sku)
    assert record_successful_stars_payment(user_id=buyer, payload=build_stars_payload(buyer_user_id=buyer, package_id=sku),
                                          total_amount=stars_price, currency="XTR", telegram_charge_id="sales-desk-stars-" + suffix).completed
    assert sales_desk.get_lead(lead_id)["revenue_by_currency"] == {"RUB": price * 100, "XTR": stars_price}
    for number, amount, remaining in ((1, 1, (price - 1) * 100), (2, price - 1, 0)):
        refund = record_yookassa_refund({"event": "refund.succeeded", "object": {
            "id": f"sales-desk-refund-{suffix}-{number}", "status": "succeeded", "payment_id": payment_id,
            "amount": {"value": f"{amount}.00", "currency": "RUB"},
        }})
        assert refund.ok
        current = sales_desk.get_lead(lead_id)
        assert current["revenue_minor"] == remaining and current["revenue_evidence_complete"]
        assert current["revenue_by_currency"] == ({"RUB": remaining, "XTR": stars_price} if remaining else {"XTR": stars_price})
        assert current["stage"] == "won" and current["verified_purchases"] == 2
        report = sales_desk.sales_desk_snapshot(filter_name="won", limit=50, sync=False)
        card = next(lead for lead in report["leads"] if lead["id"] == lead_id)
        assert card["revenue_by_currency"] == current["revenue_by_currency"]
        assert card["revenue_evidence_complete"] and card["verified_purchases"] == 2
        assert f"{stars_price} ⭐" in sales_desk.format_lead_card(card)
        assert "Подтверждённые чистые поступления" in sales_desk.format_sales_overview(report)
    print("POSTGRES_CI_SALES_DESK_NET_RECEIPT_OK")



def _exercise_continue_reminder_preferences() -> None:
    """Ordinary isolated messenger preferences and canonical queue readback."""
    from datetime import datetime, timezone
    from core.time_utils import normalize_utc_iso
    from services import delivery_preferences as delivery
    from services.jobs import add_job, replace_continue_reminder
    from services.messenger.text_ui import handle_incoming_text
    from services.pending import peek_pending

    base = 7_000_000_000 + uuid.uuid4().int % 1_000_000_000
    from handlers.flow.settings_core import _persist_user_time
    telegram_user = base + 2
    _persist_user_time(telegram_user, "work", "08:30")
    _persist_user_time(telegram_user, "home", "19:15")
    with db() as conn:
        assert tuple(conn.execute("SELECT work_time, home_time FROM users WHERE user_id=?", (telegram_user,)).fetchone().values()) == ("08:30", "19:15")
    for offset, platform in enumerate(("vk", "max")):
        external = base + offset

        def send(text: str):
            return handle_incoming_text(external, platform=platform, external_user_id=str(external), text=text)

        uid, _ = send("settings:time:work")
        pending = peek_pending(uid)
        assert pending is not None and pending.kind == "set_time"
        assert "HH:MM" in send("25:15")[1][0].text
        assert peek_pending(uid) is pending
        assert "02:30" in send("02:30")[1][0].text and peek_pending(uid) is None
        assert "Europe/Amsterdam" in send("timezone Europe/Amsterdam")[1][0].text
        assert add_job(uid, "remind_other", "2099-12-24T11:00:00+00:00", {"fixture": True})
        with patch.object(delivery, "utc_now", return_value=datetime(2027, 3, 27, 12, tzinfo=timezone.utc)):
            reply = send("remind_continue_tomorrow")[1][0].text
        assert "03:30" in reply and "Europe/Amsterdam" in reply
        with db() as conn:
            assert conn.execute("SELECT work_time FROM users WHERE user_id=?", (uid,)).fetchone()[0] == "02:30"
            rows = conn.execute("SELECT id,run_at_utc FROM jobs WHERE user_id=? AND job_type='remind_continue' AND done_at IS NULL", (uid,)).fetchall()
            assert len(rows) == 1 and normalize_utc_iso(rows[0][1]) == "2027-03-28T01:30:00+00:00"
        assert "02:30" in delivery.schedule_continue_tomorrow(uid, now_utc=datetime(2027, 10, 30, 12, tzinfo=timezone.utc))
        with db() as conn:
            rows = conn.execute("SELECT id,run_at_utc FROM jobs WHERE user_id=? AND job_type='remind_continue' AND done_at IS NULL", (uid,)).fetchall()
            assert len(rows) == 1 and normalize_utc_iso(rows[0][1]) == "2027-10-31T00:30:00+00:00"
            prior = rows[0][0]
            conn.execute("UPDATE jobs SET locked_at=? WHERE id=?", ("2027-10-31T00:30:00+00:00", prior))
        assert not replace_continue_reminder(uid, "2099-12-25T01:30:00+00:00", {"src": "full_access", "hhmm": "02:30"})
        with db() as conn:
            assert conn.execute("SELECT id FROM jobs WHERE user_id=? AND job_type='remind_continue' AND done_at IS NULL", (uid,)).fetchone()[0] == prior
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND job_type='remind_other'", (uid,)).fetchone()[0] == 1
    print("POSTGRES_CI_CONTINUE_REMINDER_PREFERENCES_OK")


def main() -> int:
    _assert_ci_guardrails()
    init_db()
    _exercise_growth_activity_observation()
    _exercise_commercial_report_probe_exclusion()
    _exercise_weekly_budget_observation_identity()
    _exercise_weekly_budget_warning_notifications()
    _exercise_nested_postgres_scope()
    _exercise_exclusive_candidate_actor_scope()
    _exercise_wide_messenger_account()
    _, charge_id = _exercise_payment_and_refund()
    _assert_ledgers(charge_id)
    _exercise_concurrent_refunded_payment_replay()
    _exercise_concurrent_payment_grant()
    _exercise_concurrent_distinct_wallet_credits()
    _exercise_payment_retry_claim_concurrency()
    _exercise_atomic_demo_schedule()
    _exercise_shared_demo_session_and_status()
    _exercise_candidate_demo_claim_scope()
    _exercise_concurrent_media_cache_rejection()
    _exercise_yookassa_checkout_quote()
    _exercise_concurrent_catalog_edit()
    _exercise_direct_campaign_measurement()
    _exercise_public_package_sales_report()
    _exercise_direct_configuration_review()
    _exercise_native_direct_measurement()
    _exercise_atomic_global_budget_reservation()
    _exercise_versioned_weekly_budget_policy()
    _exercise_advertising_funding_requests()
    _exercise_scoped_growth_budget_policy()
    _exercise_direct_balance_observation()
    _exercise_vk_funding_local_plan()
    _exercise_admin_destination_link_concurrency()
    _exercise_metrika_goal_claim_and_reconciliation()
    _exercise_advertising_reconciliation_backlog()
    _exercise_gift_payment_claim_and_refund_ltv()
    _exercise_conversion_hub_canonical_money()
    _exercise_native_gift_claim_actor_and_reset()
    _exercise_legacy_duration_gift()
    asyncio.run(_exercise_private_commercial_entry_journey())
    _exercise_conversion_sources_readiness()
    _exercise_sales_desk_net_receipt_readback()
    _exercise_continue_reminder_preferences()
    print("POSTGRES_CI_SMOKE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
