"""Purchases registry: service layer, agent tools, and REST API.

Purchases are registered on a real Postgres (migrations applied) and are
deliberately separate from Pluggy transactions.
"""

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from finassist.api.routes import router
from finassist.core.config import Settings
from finassist.db.models import Purchase, Transaction, User
from finassist.integrations.pluggy.client import PluggyClient
from finassist.repositories.memories import MemoryRepository
from finassist.repositories.users import UserRepository
from finassist.services.agent.tools import TOOLS, ToolDispatcher
from finassist.services.finance import FinanceService
from finassist.services.purchases import PurchaseCreate, PurchaseService
from finassist.services.sync import BackgroundSyncScheduler, SyncService

pytestmark = pytest.mark.integration


def _item(
    *,
    name: str = "Arroz 5kg",
    purchase_date: date = date(2026, 11, 1),
    price: Decimal = Decimal("25.50"),
    category: str | None = "Alimentação",
    merchant: str | None = "Mercado X",
    quantity: Decimal = Decimal("1"),
    currency_code: str = "BRL",
    exchange_rate_to_usd: Decimal | None = Decimal("0.19"),
    payment_method: str | None = "Pix",
    receipt_ref: str | None = "mercado-x-2026-11-01",
    source: str | None = "test",
) -> PurchaseCreate:
    return PurchaseCreate(
        name=name,
        purchase_date=purchase_date,
        price=price,
        category=category,
        merchant=merchant,
        quantity=quantity,
        currency_code=currency_code,
        exchange_rate_to_usd=exchange_rate_to_usd,
        payment_method=payment_method,
        receipt_ref=receipt_ref,
        source=source,
    )


async def _user(session: AsyncSession, telegram_id: int = 123) -> User:
    user = await UserRepository(session).upsert(telegram_id, "Renato")
    await session.commit()
    return user


async def test_service_register_search_summary_update_delete(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    service = PurchaseService(db_session)
    created = await service.add_purchases(
        user_id=user.id,
        items=[
            _item(),
            _item(
                name="Feijão carioca 1kg",
                price=Decimal("17.80"),
                quantity=Decimal("2"),
                exchange_rate_to_usd=None,
            ),
            _item(
                name="Teclado mecânico",
                purchase_date=date(2026, 11, 5),
                price=Decimal("59.99"),
                category="Compras",
                merchant=None,
                currency_code="usd",
                exchange_rate_to_usd=Decimal("1"),
                payment_method="Cartão de crédito",
                receipt_ref=None,
            ),
        ],
    )
    await db_session.commit()

    assert created[0].currency_code == "BRL"
    assert created[0].amount_usd == Decimal("25.50") * Decimal("0.19")
    assert created[1].amount_usd is None
    assert created[2].currency_code == "USD"

    by_search = await service.list_purchases(user_id=user.id, search="arroz")
    assert by_search.total_count == 1
    assert by_search.purchases[0].name == "Arroz 5kg"

    by_merchant = await service.list_purchases(user_id=user.id, merchant="mercado x")
    assert by_merchant.total_count == 2

    by_category = await service.list_purchases(user_id=user.id, category="alimentação")
    assert by_category.total_count == 2

    by_currency = await service.list_purchases(user_id=user.id, currency_code="usd")
    assert by_currency.total_count == 1

    by_receipt = await service.list_purchases(user_id=user.id, receipt_ref="mercado-x-2026-11-01")
    assert by_receipt.total_count == 2

    summary = await service.summarize_purchases(user_id=user.id)
    assert summary.totals_by_currency == {"BRL": Decimal("43.30"), "USD": Decimal("59.99")}
    assert summary.total_usd_known == Decimal("25.50") * Decimal("0.19") + Decimal("59.99")
    assert summary.with_exchange_rate_count == 2
    assert summary.without_exchange_rate_count == 1
    assert {(row.key, row.currency) for row in summary.rows} == {
        ("Alimentação", "BRL"),
        ("Compras", "USD"),
    }

    monthly = await service.summarize_purchases(user_id=user.id, group_by="month")
    assert {row.key for row in monthly.rows} == {"2026-11"}

    updated = await service.update_purchase(
        user_id=user.id,
        purchase_id=created[0].short_id,
        fields={"price": Decimal("27.00"), "category": "  Mercearia "},
    )
    assert updated is not None
    assert updated.price == Decimal("27.00")
    assert updated.category == "Mercearia"

    fetched = await service.get_purchase(user_id=user.id, purchase_id=created[0].id)
    assert fetched is not None and fetched.short_id == created[0].short_id

    assert await service.delete_purchase(user_id=user.id, purchase_id=created[0].short_id)
    assert await service.get_purchase(user_id=user.id, purchase_id=created[0].id) is None
    assert await service.delete_purchase(user_id=user.id, purchase_id=created[0].short_id) is False

    # Purchases are scoped per user.
    other = await _user(db_session, telegram_id=999)
    others = await service.list_purchases(user_id=other.id)
    assert others.total_count == 0


async def test_service_validation_and_batch_atomicity(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    service = PurchaseService(db_session)
    user_id = user.id

    invalid_items = [
        _item(name="   "),
        _item(price=Decimal("-1")),
        _item(quantity=Decimal("0")),
        _item(currency_code="BR"),
        _item(currency_code="B1R"),
        _item(exchange_rate_to_usd=Decimal("0")),
        _item(exchange_rate_to_usd=Decimal("-0.5")),
    ]
    for item in invalid_items:
        with pytest.raises(ValueError, match=r".+"):
            await service.add_purchases(user_id=user_id, items=[item])

    # A batch with one invalid item registers nothing.
    with pytest.raises(ValueError, match="negative"):
        await service.add_purchases(
            user_id=user_id, items=[_item(), _item(name="X", price=Decimal("-5"))]
        )
    assert (await service.list_purchases(user_id=user_id)).total_count == 0

    with pytest.raises(ValueError, match="date_from"):
        await service.list_purchases(
            user_id=user_id, date_from=date(2026, 12, 1), date_to=date(2026, 11, 1)
        )


async def test_tool_dispatcher_purchases_round_trip(
    db_session: AsyncSession, engine: AsyncEngine, settings: Settings
) -> None:
    user = await _user(db_session)
    tool_names = {tool["function"]["name"] for tool in TOOLS}
    assert {
        "add_purchases",
        "list_purchases",
        "summarize_purchases",
        "update_purchase",
        "delete_purchase",
    } <= tool_names

    async with httpx.AsyncClient() as http:
        pluggy = PluggyClient(
            http, base_url="https://pluggy.test", client_id="id", client_secret="s"
        )
        scheduler = BackgroundSyncScheduler(
            async_sessionmaker(engine, expire_on_commit=False), pluggy, settings
        )
        dispatcher = ToolDispatcher(
            FinanceService(db_session),
            SyncService(db_session, pluggy, settings),
            scheduler,
            MemoryRepository(db_session),
            PurchaseService(db_session),
            user,
        )

        added = json.loads(
            await dispatcher.dispatch(
                "add_purchases",
                json.dumps(
                    {
                        "items": [
                            {
                                "name": "Gasolina",
                                "price": 120.5,
                                "purchase_date": "2026-11-02",
                                "category": "Transporte",
                                "merchant": "Posto Y",
                            }
                        ]
                    }
                ),
            )
        )
        assert added["count"] == 1
        assert Decimal(added["data"][0]["price"]) == Decimal("120.50")
        assert added["data"][0]["currency_code"] == "BRL"
        assert added["data"][0]["source"] == "agent_tool"
        short_id = added["data"][0]["short_id"]
        await db_session.commit()

        listed = json.loads(
            await dispatcher.dispatch("list_purchases", json.dumps({"search": "posto y"}))
        )
        assert listed["data"]["total_count"] == 1

        summary = json.loads(
            await dispatcher.dispatch("summarize_purchases", json.dumps({"group_by": "category"}))
        )
        assert {k: Decimal(v) for k, v in summary["data"]["totals_by_currency"].items()} == {
            "BRL": Decimal("120.50")
        }

        rejected = json.loads(
            await dispatcher.dispatch(
                "add_purchases",
                json.dumps({"items": [{"name": "X", "price": -5, "purchase_date": "2026-11-02"}]}),
            )
        )
        assert "error" in rejected

        updated = json.loads(
            await dispatcher.dispatch(
                "update_purchase", json.dumps({"purchase_id": short_id, "price": 99.9})
            )
        )
        assert Decimal(updated["data"]["price"]) == Decimal("99.90")

        deleted = json.loads(
            await dispatcher.dispatch("delete_purchase", json.dumps({"purchase_id": short_id}))
        )
        assert deleted == {"status": "deleted"}

    # Registration lives only in the purchases table, never in Pluggy transactions.
    assert (await db_session.scalar(select(func.count()).select_from(Purchase))) == 0
    assert (await db_session.scalar(select(func.count()).select_from(Transaction))) == 0


async def test_purchases_api_crud_and_auth(db_session: AsyncSession, engine: AsyncEngine) -> None:
    api_settings = Settings(
        telegram_bot_token="t",
        pluggy_client_id="id",
        pluggy_client_secret="s",
        openrouter_api_key="k",
        telegram_allowed_user_ids=[123],
        api_token="secret-token",
    )
    app = FastAPI()
    app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
    app.state.settings = api_settings
    app.include_router(router)
    headers = {"Authorization": "Bearer secret-token"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        payload = {
            "items": [
                {
                    "name": "Arroz 5kg",
                    "purchase_date": "2026-11-01",
                    "price": "25.50",
                    "category": "Alimentação",
                    "merchant": "Mercado X",
                    "exchange_rate_to_usd": "0.19",
                }
            ]
        }
        assert (await client.post("/purchases", json=payload)).status_code == 401

        created = await client.post("/purchases", json=payload, headers=headers)
        assert created.status_code == 201
        body = created.json()
        assert body["total_count"] == 1
        assert body["purchases"][0]["currency_code"] == "BRL"
        purchase_id = body["purchases"][0]["id"]
        short_id = body["purchases"][0]["short_id"]

        listed = await client.get("/purchases", params={"search": "arroz"}, headers=headers)
        assert listed.status_code == 200
        assert listed.json()["total_count"] == 1

        summary = await client.get("/purchases/summary", headers=headers)
        assert summary.status_code == 200
        assert {k: Decimal(str(v)) for k, v in summary.json()["totals_by_currency"].items()} == {
            "BRL": Decimal("25.50")
        }

        assert (await client.get("/purchases/deadbeef", headers=headers)).status_code == 404

        patched = await client.patch(
            f"/purchases/{short_id}", json={"price": "30.00"}, headers=headers
        )
        assert patched.status_code == 200
        assert Decimal(str(patched.json()["price"])) == Decimal("30.00")

        invalid = await client.post(
            "/purchases",
            json={"items": [{**payload["items"][0], "price": "-1"}]},
            headers=headers,
        )
        assert invalid.status_code == 422

        deleted = await client.delete(f"/purchases/{purchase_id}", headers=headers)
        assert deleted.status_code == 200
        assert (await client.get(f"/purchases/{purchase_id}", headers=headers)).status_code == 404
