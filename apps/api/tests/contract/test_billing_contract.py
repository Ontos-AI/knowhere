import asyncio
import hmac
import importlib
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta, timezone
from time import time
from typing import cast
from uuid import uuid4

import pytest
from httpx import AsyncClient
from pytest import MonkeyPatch
from sqlalchemy import text

from shared.core.billing import BillingCalculator
from shared.core.config.billing import BillingConfig
from shared.utils.api_keys import hash_api_key
from tests.support.contract_database import ContractDatabase


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _insert_api_key_for_user(user_id: str, api_key: str) -> None:
    timestamp = _utc_now()
    api_key_id = f"key_{uuid4().hex[:12]}"
    await ContractDatabase.execute(
        """
        INSERT INTO api_keys (
            id,
            user_id,
            key_hash,
            key_mask,
            name,
            enabled_modules,
            is_active,
            created_at
        ) VALUES (
            :id,
            :user_id,
            :key_hash,
            :key_mask,
            :name,
            CAST(:enabled_modules AS JSON),
            :is_active,
            :created_at
        )
        """,
        {
            "id": api_key_id,
            "user_id": user_id,
            "key_hash": hash_api_key(api_key),
            "key_mask": f"{api_key[:8]}...{api_key[-4:]}",
            "name": f"Contract API Key {user_id}",
            "enabled_modules": json.dumps(["all"]),
            "is_active": True,
            "created_at": timestamp,
        },
    )


def test_billing_config_should_default_to_one_dollar_fifty_per_hundred_pages(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.delenv("MICRO_DOLLARS_PER_PAGE", raising=False)

    config: BillingConfig = BillingConfig(_env_file=None)

    assert config.MICRO_DOLLARS_PER_PAGE == 15_000


def test_billing_calculator_should_charge_one_dollar_fifty_per_hundred_pages() -> None:
    calculator: BillingCalculator = BillingCalculator(price_per_page_micros=15_000)
    charge = calculator.calculate_page_cost(100)

    assert charge.amount == 1_500_000
    assert charge.to_credit() == 1.5
    assert (
        calculator.format_description(100, "contract.pdf")
        == "Document processing: contract.pdf (100 pages @ $0.0150/page)"
    )


@pytest.mark.asyncio
async def test_should_return_the_authenticated_users_initialized_credits_balance(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        response = await api_client.get("/api/v1/billing/credits")

    assert response.status_code == 200
    assert response.json() == {"credits_balance": 5.0}


@pytest.mark.asyncio
async def test_should_initialize_missing_user_balance_during_tier_lookup(
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
) -> None:
    user_id = f"contract-missing-balance-{uuid4().hex[:12]}"
    api_key = f"sk_contract_{uuid4().hex[:24]}"

    async with api_client_factory() as api_client:
        await ContractDatabase.insert_user(user_id=user_id)
        await _insert_api_key_for_user(user_id, api_key)
        api_client.headers.update({"Authorization": f"Bearer {api_key}"})

        response = await api_client.get("/api/v1/billing/credits")
        balance_row = await ContractDatabase.fetch_one(
            """
            SELECT credits_balance, user_tier
            FROM user_balances
            WHERE user_id = :user_id
            """,
            {"user_id": user_id},
        )
        transaction_row = await ContractDatabase.fetch_one(
            """
            SELECT credits_amount, transaction_type
            FROM credits_transactions
            WHERE user_id = :user_id
              AND transaction_type = 'initial_grant'
            """,
            {"user_id": user_id},
        )
        payment_row = await ContractDatabase.fetch_one(
            """
            SELECT credits_amount, payment_type, status
            FROM payment_records
            WHERE user_id = :user_id
              AND payment_type = 'system_grant'
            """,
            {"user_id": user_id},
        )

    assert response.status_code == 200
    assert response.json() == {"credits_balance": 5.0}
    assert balance_row == {"credits_balance": 5_000_000, "user_tier": "free"}
    assert transaction_row == {
        "credits_amount": 5_000_000,
        "transaction_type": "initial_grant",
    }
    assert payment_row == {
        "credits_amount": 5_000_000,
        "payment_type": "system_grant",
        "status": "succeeded",
    }


@pytest.mark.asyncio
async def test_should_initialize_missing_user_balance_once_for_concurrent_requests(
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
) -> None:
    user_id = f"contract-concurrent-balance-{uuid4().hex[:12]}"
    api_key = f"sk_contract_{uuid4().hex[:24]}"

    async with api_client_factory() as api_client:
        await ContractDatabase.insert_user(user_id=user_id)
        await _insert_api_key_for_user(user_id, api_key)
        api_client.headers.update({"Authorization": f"Bearer {api_key}"})

        responses = await asyncio.gather(
            *[api_client.get("/api/v1/billing/credits") for _ in range(8)]
        )

        balance_row = await ContractDatabase.fetch_one(
            """
            SELECT credits_balance, user_tier
            FROM user_balances
            WHERE user_id = :user_id
            """,
            {"user_id": user_id},
        )
        transaction_count_row = await ContractDatabase.fetch_one(
            """
            SELECT COUNT(*) AS count
            FROM credits_transactions
            WHERE user_id = :user_id
              AND transaction_type = 'initial_grant'
            """,
            {"user_id": user_id},
        )
        payment_count_row = await ContractDatabase.fetch_one(
            """
            SELECT COUNT(*) AS count
            FROM payment_records
            WHERE user_id = :user_id
              AND payment_type = 'system_grant'
            """,
            {"user_id": user_id},
        )

    assert all(response.status_code == 200 for response in responses)
    assert all(
        response.json() == {"credits_balance": 5.0} for response in responses
    )
    assert balance_row == {"credits_balance": 5_000_000, "user_tier": "free"}
    assert transaction_count_row == {"count": 1}
    assert payment_count_row == {"count": 1}


async def _wait_until_blocked(backend_pid: int) -> None:
    for _ in range(300):
        activity = await ContractDatabase.fetch_one(
            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid",
            {"pid": backend_pid},
        )
        if activity is not None and activity["wait_event_type"] == "Lock":
            return
        await asyncio.sleep(0.05)
    raise AssertionError("The second credit change never waited for the first one")


@pytest.mark.asyncio
async def test_should_expire_an_old_grant_once_for_concurrent_credit_changes(
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
) -> None:
    user_id = f"contract-credit-expiry-{uuid4().hex[:12]}"
    expired_grant = 10_000_000
    refund = 1_000_000

    async with api_client_factory():
        from shared.core.database import get_db_context
        from shared.services.billing import CreditsService

        # The grant has no recent payment record, so it is past its valid period.
        await ContractDatabase.insert_user(user_id=user_id)
        await ContractDatabase.insert_user_balance(
            user_id=user_id, credits_balance=expired_grant
        )
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id=user_id,
            credits_amount=expired_grant,
            transaction_type="purchase",
            created_at=_utc_now() - timedelta(days=400),
        )

        credits = CreditsService()
        async with get_db_context() as first, get_db_context() as second:
            await credits.add_credits(
                first, user_id, refund, "first", transaction_type="refund"
            )
            backend_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(backend_pid, int)
            second_change = asyncio.create_task(
                credits.add_credits(
                    second, user_id, refund, "second", transaction_type="refund"
                )
            )
            try:
                await _wait_until_blocked(backend_pid)
            finally:
                await first.commit()
            await second_change
            await second.commit()

        ledger_row = await ContractDatabase.fetch_one(
            """
            SELECT
                CAST(SUM(credits_amount) AS BIGINT) AS balance,
                COUNT(*) FILTER (WHERE transaction_type = 'expiration') AS expirations
            FROM credits_transactions
            WHERE user_id = :user_id
            """,
            {"user_id": user_id},
        )
        balance_row = await ContractDatabase.fetch_one(
            "SELECT credits_balance FROM user_balances WHERE user_id = :user_id",
            {"user_id": user_id},
        )

    assert ledger_row == {"balance": 2 * refund, "expirations": 1}
    assert balance_row == {"credits_balance": 2 * refund}


@pytest.mark.asyncio
async def test_should_not_register_billing_routes_when_billing_is_disabled(
    monkeypatch: MonkeyPatch,
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
) -> None:
    monkeypatch.setenv("BILLING_ENABLED", "false")

    async with api_client_factory() as api_client:
        response = await api_client.get("/api/v1/billing/credits")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_should_return_usage_statistics_for_the_requested_period(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    now = _utc_now()

    async with developer_api_client_factory() as api_client:
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id="local-dev-user",
            credits_amount=-1_250_000,
            transaction_type="usage",
            created_at=now - timedelta(days=3),
        )
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id="local-dev-user",
            credits_amount=-500_000,
            transaction_type="usage",
            created_at=now - timedelta(days=2),
        )
        await ContractDatabase.insert_user(user_id="contract-billing-other-user")
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id="contract-billing-other-user",
            credits_amount=-9_000_000,
            transaction_type="usage",
            created_at=now - timedelta(days=1),
        )

        response = await api_client.get(
            "/api/v1/billing/usage",
            params={"period": "month"},
        )

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())

    assert response_json["period"] == "month"
    assert response_json["total_credits_used"] == 1.75
    assert response_json["api_calls_count"] == 2
    assert response_json["success_rate"] == 95.0
    assert response_json["average_response_time"] == 0.0
    assert response_json["top_endpoints"] == []


@pytest.mark.asyncio
async def test_should_return_only_the_authenticated_users_transaction_history(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    now = _utc_now()
    newest_transaction_id = str(uuid4())
    older_transaction_id = str(uuid4())

    async with developer_api_client_factory() as api_client:
        await ContractDatabase.insert_credits_transaction(
            transaction_id=older_transaction_id,
            user_id="local-dev-user",
            credits_amount=-1_000_000,
            transaction_type="usage",
            description="Older billing history item",
            created_at=now - timedelta(hours=2),
        )
        await ContractDatabase.insert_credits_transaction(
            transaction_id=newest_transaction_id,
            user_id="local-dev-user",
            credits_amount=2_000_000,
            transaction_type="refund",
            description="Newest billing history item",
            created_at=now - timedelta(hours=1),
        )
        await ContractDatabase.insert_user(user_id="contract-billing-history-other")
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id="contract-billing-history-other",
            credits_amount=-7_000_000,
            transaction_type="usage",
            description="Should be filtered out",
            created_at=now,
        )

        response = await api_client.get("/api/v1/billing/history")

    assert response.status_code == 200

    response_json = cast(list[dict[str, object]], response.json())
    response_ids = [cast(str, item["id"]) for item in response_json]

    assert newest_transaction_id in response_ids
    assert older_transaction_id in response_ids
    assert response_ids.index(newest_transaction_id) < response_ids.index(
        older_transaction_id
    )
    newest_item = next(item for item in response_json if item["id"] == newest_transaction_id)
    assert newest_item["credits_amount"] == 2.0
    assert newest_item["transaction_type"] == "refund"
    assert newest_item["description"] == "Newest billing history item"


@pytest.mark.asyncio
async def test_should_compute_parse_usage_metrics_from_seeded_jobs_and_transactions(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    now = _utc_now()

    async with developer_api_client_factory() as api_client:
        await ContractDatabase.insert_price_config(
            price_id="price_contract_credits_2",
            product_type="credits_package",
            plan_id="credits_2",
            credits_amount=2_000_000,
            amount_cents=400,
        )
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id="local-dev-user",
            credits_amount=-2_000_000,
            transaction_type="usage",
            created_at=now - timedelta(minutes=10),
        )
        await ContractDatabase.insert_credits_transaction(
            transaction_id=str(uuid4()),
            user_id="local-dev-user",
            credits_amount=500_000,
            transaction_type="refund",
            created_at=now - timedelta(minutes=5),
        )
        await ContractDatabase.insert_job(
            job_id=f"job_{uuid4().hex[:12]}",
            user_id="local-dev-user",
            status="done",
            created_at=now - timedelta(seconds=40),
            updated_at=now - timedelta(seconds=30),
        )
        await ContractDatabase.insert_job(
            job_id=f"job_{uuid4().hex[:12]}",
            user_id="local-dev-user",
            status="failed",
            created_at=now - timedelta(seconds=30),
            updated_at=now,
        )
        await ContractDatabase.insert_job(
            job_id=f"job_{uuid4().hex[:12]}",
            user_id="local-dev-user",
            status="pending",
            created_at=now - timedelta(seconds=20),
            updated_at=now - timedelta(seconds=10),
        )

        response = await api_client.get("/api/v1/billing/parse-usage")

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())

    assert response_json["request_total"] == 0
    assert response_json["mom_growth"] == 0.0
    assert response_json["credits_used"] == 1.5
    assert response_json["estimated_amount"] == 3.0
    assert response_json["success_rate"] == 50.0
    assert response_json["avg_processing_time"] == 20.0


@pytest.mark.asyncio
async def test_should_split_subscriptions_and_credit_packages_in_price_configs(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        await ContractDatabase.insert_price_config(
            price_id="price_contract_plus",
            product_type="subscription",
            plan_id="plus",
            amount_cents=999,
            extra_metadata={
                "display_name": "Plus Plan",
                "description": "Subscription tier",
                "features": ["jobs", "priority"],
                "frontend_config": {"popular": True},
            },
        )
        await ContractDatabase.insert_price_config(
            price_id="price_contract_credits_500",
            product_type="credits_package",
            plan_id="credits_500",
            credits_amount=500_000_000,
            amount_cents=2500,
            extra_metadata={"display_name": "500 Credits"},
        )

        response = await api_client.get("/api/v1/billing/price-configs")

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())
    subscriptions = cast(list[dict[str, object]], response_json["subscriptions"])
    credits_packages = cast(list[dict[str, object]], response_json["credits_packages"])

    assert len(subscriptions) == 1
    assert subscriptions[0]["plan_id"] == "plus"
    assert subscriptions[0]["name"] == "Plus Plan"
    assert subscriptions[0]["popular"] is True

    assert len(credits_packages) == 1
    assert credits_packages[0]["plan_id"] == "credits_500"
    assert credits_packages[0]["name"] == "500 Credits"
    assert credits_packages[0]["credits_amount"] == 500.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("signature", "description"),
    [
        (None, "Stripe-Signature header is required"),
        ("invalid-signature", "Stripe-Signature could not be verified"),
    ],
    ids=["missing-signature", "invalid-signature"],
)
async def test_should_return_bad_request_for_an_invalid_stripe_webhook_signature(
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    signature: str | None,
    description: str,
) -> None:
    headers: dict[str, str] = (
        {"Stripe-Signature": signature} if signature is not None else {}
    )
    async with api_client_factory() as api_client:
        response = await api_client.post(
            "/api/v1/billing/webhook", content=b"{}", headers=headers
        )

    assert response.status_code == 400
    assert response.headers["x-request-id"]

    response_json = cast(dict[str, object], response.json())
    error = cast(dict[str, object], response_json["error"])

    assert response_json["success"] is False
    assert error["code"] == "INVALID_ARGUMENT"
    assert error["message"] == "Invalid webhook signature"
    assert error["details"] == {
        "violations": [{"field": "Stripe-Signature", "description": description}],
    }


def _sign_stripe_webhook_payload(payload: bytes, secret: str) -> str:
    timestamp: int = int(time())
    message: bytes = f"{timestamp}.".encode() + payload
    signature: str = hmac.digest(secret.encode(), message, "sha256").hex()
    return f"t={timestamp},v1={signature}"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_malformed", [False, True], ids=["valid", "malformed"])
async def test_should_verify_stripe_webhook_before_handling_the_event(
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    is_malformed: bool,
) -> None:
    payload: bytes = (
        b"{"
        if is_malformed
        else b'{"id":"evt_contract","object":"event","type":"customer.created"}'
    )
    async with api_client_factory() as api_client:
        from shared.core.config import settings

        secret: str | None = settings.STRIPE_WEBHOOK_SECRET
        assert secret
        response = await api_client.post(
            "/api/v1/billing/webhook",
            content=payload,
            headers={"Stripe-Signature": _sign_stripe_webhook_payload(payload, secret)},
        )

    if is_malformed:
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
        assert response.json()["error"]["message"] == "Invalid webhook payload"
    else:
        assert response.status_code == 200
        assert response.json() == {"status": "ignored", "event_type": "customer.created"}


@pytest.mark.asyncio
async def test_should_return_server_error_when_processing_a_verified_stripe_event_fails(
    api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: MonkeyPatch,
) -> None:
    payload: bytes = b'{"id":"evt_contract","object":"event","type":"checkout.session.completed"}'

    async def fail_after_verification(*_args: object) -> None:
        raise ValueError("Simulated payment processing failure")

    async with api_client_factory() as api_client:
        from app.services.billing.stripe_webhook_service import StripeWebhookService
        from shared.core.config import settings

        secret: str | None = settings.STRIPE_WEBHOOK_SECRET
        assert secret
        monkeypatch.setattr(StripeWebhookService, "_dispatch_event", fail_after_verification)
        response = await api_client.post(
            "/api/v1/billing/webhook",
            content=payload,
            headers={"Stripe-Signature": _sign_stripe_webhook_payload(payload, secret)},
        )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
async def test_should_return_a_checkout_url_when_buying_a_credit_package(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    class FakeStripePurchaseService:
        async def create_credits_package_checkout_session(
            self,
            db,
            user_id: str,
            price_id: str,
            success_url: str,
            cancel_url: str,
            quantity: int,
            email: str | None = None,
        ) -> str:
            assert user_id == "local-dev-user"
            assert price_id == "price_contract_package"
            assert quantity == 2
            assert email == "local-dev-user@knowhere.local"
            assert success_url.endswith("type=credits_package")
            assert cancel_url.endswith("canceled=true")
            return "https://checkout.stripe.test/session/contract-package"

    async with developer_api_client_factory() as api_client:
        billing_service_module = importlib.import_module(
            "app.services.billing.billing_command_workflow"
        )
        monkeypatch.setattr(
            billing_service_module,
            "StripePurchaseService",
            FakeStripePurchaseService,
        )
        response = await api_client.post(
            "/api/v1/billing/buy-credits-package",
            json={"price_id": "price_contract_package", "quantity": 2},
        )

    assert response.status_code == 200
    assert response.json() == {
        "checkout_url": "https://checkout.stripe.test/session/contract-package",
        "session_id": "",
    }


@pytest.mark.asyncio
async def test_should_return_a_payment_intent_payload_when_buying_credits(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    class FakeStripePurchaseService:
        async def create_payment_intent(
            self,
            user_id: str,
            amount: int,
            credits_amount: int,
            currency: str = "usd",
        ) -> dict[str, str]:
            assert user_id == "local-dev-user"
            assert amount == 700
            assert credits_amount == 350_000_000
            assert currency == "cny"
            return {
                "client_secret": "pi_contract_secret",
                "payment_intent_id": "pi_contract_id",
            }

    async with developer_api_client_factory() as api_client:
        billing_service_module = importlib.import_module(
            "app.services.billing.billing_command_workflow"
        )
        monkeypatch.setattr(
            billing_service_module,
            "StripePurchaseService",
            FakeStripePurchaseService,
        )
        response = await api_client.post(
            "/api/v1/billing/buy-credits",
            json={"credits_amount": 350},
        )

    assert response.status_code == 200
    assert response.json() == {
        "client_secret": "pi_contract_secret",
        "payment_intent_id": "pi_contract_id",
    }


@pytest.mark.asyncio
async def test_should_delegate_the_webhook_endpoint_to_the_stripe_webhook_service(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    class FakeStripeWebhookService:
        async def handle_webhook(
            self,
            db,
            *,
            payload: bytes,
            sig_header: str,
        ) -> dict[str, object]:
            del db
            assert payload == b'{"type":"payment_intent.succeeded"}'
            assert sig_header == "sig_contract"
            return {
                "status": "success",
                "event_type": "payment_intent.succeeded",
                "user_id": "local-dev-user",
            }

    async with developer_api_client_factory() as api_client:
        billing_service_module = importlib.import_module(
            "app.services.billing.billing_command_workflow"
        )
        monkeypatch.setattr(
            billing_service_module,
            "StripeWebhookService",
            FakeStripeWebhookService,
        )
        response = await api_client.post(
            "/api/v1/billing/webhook",
            content=b'{"type":"payment_intent.succeeded"}',
            headers={"stripe-signature": "sig_contract"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "event_type": "payment_intent.succeeded",
        "user_id": "local-dev-user",
    }
