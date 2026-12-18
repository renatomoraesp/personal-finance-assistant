import secrets
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from finassist.core.config import Settings, get_settings
from finassist.db.models import User
from finassist.repositories.purchases import PurchaseGroupBy
from finassist.repositories.users import UserRepository
from finassist.services.purchases import PurchaseCreate, PurchaseDTO, PurchaseService

router = APIRouter()


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> dict[str, str]:
    session_factory = request.app.state.session_factory
    try:
        async with session_factory() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ok"}


# --- Purchases registry API -------------------------------------------------
# For external LLM agents / scripts registering and querying purchases
# directly. Acts for the configured single user (the first allowlisted
# Telegram id). Authenticated with ``API_TOKEN`` when one is set.


class PurchaseCreateIn(BaseModel):
    name: str = Field(min_length=1)
    purchase_date: date
    price: Decimal = Field(ge=0)
    category: str | None = None
    merchant: str | None = None
    quantity: Decimal = Field(default=Decimal("1"), gt=0)
    currency_code: str = "BRL"
    exchange_rate_to_usd: Decimal | None = Field(default=None, gt=0)
    payment_method: str | None = None
    notes: str | None = None
    source: str | None = None
    receipt_ref: str | None = None


class PurchaseBatchIn(BaseModel):
    items: list[PurchaseCreateIn] = Field(min_length=1, max_length=100)


class PurchaseUpdateIn(BaseModel):
    name: str | None = None
    category: str | None = None
    merchant: str | None = None
    purchase_date: date | None = None
    price: Decimal | None = Field(default=None, ge=0)
    quantity: Decimal | None = Field(default=None, gt=0)
    currency_code: str | None = None
    exchange_rate_to_usd: Decimal | None = Field(default=None, gt=0)
    payment_method: str | None = None
    notes: str | None = None
    source: str | None = None
    receipt_ref: str | None = None


class PurchaseOut(BaseModel):
    id: str
    short_id: str
    name: str
    category: str | None
    merchant: str | None
    purchase_date: date
    price: Decimal
    quantity: Decimal
    currency_code: str
    exchange_rate_to_usd: Decimal | None
    amount_usd: Decimal | None
    payment_method: str | None
    notes: str | None
    source: str | None
    receipt_ref: str | None
    created_at: datetime
    updated_at: datetime


class PurchaseListOut(BaseModel):
    purchases: list[PurchaseOut]
    total_count: int


class PurchaseSummaryRowOut(BaseModel):
    key: str
    currency: str
    total: Decimal
    count: int


class PurchaseSummaryOut(BaseModel):
    rows: list[PurchaseSummaryRowOut]
    totals_by_currency: dict[str, Decimal]
    total_usd_known: Decimal
    with_exchange_rate_count: int
    without_exchange_rate_count: int


def _settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    return settings if isinstance(settings, Settings) else get_settings()


def _require_auth(request: Request, settings: Settings) -> None:
    token = settings.api_token.get_secret_value()
    if not token:
        return
    authorization = request.headers.get("authorization", "")
    provided = authorization[7:] if authorization.lower().startswith("bearer ") else ""
    provided = provided or request.headers.get("x-api-token", "")
    if not secrets.compare_digest(provided, token):
        raise HTTPException(status_code=401, detail="invalid or missing API token")


async def _session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session


async def _owner(session: AsyncSession, settings: Settings) -> User:
    if not settings.telegram_allowed_user_ids:
        raise HTTPException(
            status_code=503, detail="no allowed Telegram user configured for the purchases API"
        )
    telegram_id = settings.telegram_allowed_user_ids[0]
    user = await UserRepository(session).get_by_telegram_id(telegram_id)
    if user is None:
        user = await UserRepository(session).upsert(telegram_id, None)
    return user


def _to_out(dto: PurchaseDTO) -> PurchaseOut:
    return PurchaseOut(**asdict(dto))


def _map_value_error(exc: ValueError) -> HTTPException:
    status = 400 if str(exc).startswith("ambiguous") else 422
    return HTTPException(status_code=status, detail=str(exc))


@router.post("/purchases", response_model=PurchaseListOut, status_code=201)
async def create_purchases(
    payload: PurchaseBatchIn,
    request: Request,
    session: Annotated[AsyncSession, Depends(_session)],
) -> PurchaseListOut:
    settings = _settings(request)
    _require_auth(request, settings)
    user = await _owner(session, settings)
    items = [
        PurchaseCreate(
            name=item.name,
            purchase_date=item.purchase_date,
            price=item.price,
            category=item.category,
            merchant=item.merchant,
            quantity=item.quantity,
            currency_code=item.currency_code,
            exchange_rate_to_usd=item.exchange_rate_to_usd,
            payment_method=item.payment_method,
            notes=item.notes,
            source=item.source or "api",
            receipt_ref=item.receipt_ref,
        )
        for item in payload.items
    ]
    try:
        created = await PurchaseService(session).add_purchases(user_id=user.id, items=items)
    except ValueError as exc:
        raise _map_value_error(exc) from exc
    await session.commit()
    return PurchaseListOut(purchases=[_to_out(dto) for dto in created], total_count=len(created))


@router.get("/purchases", response_model=PurchaseListOut)
async def list_purchases(
    request: Request,
    session: Annotated[AsyncSession, Depends(_session)],
    date_from: date | None = None,
    date_to: date | None = None,
    search: str | None = None,
    category: str | None = None,
    merchant: str | None = None,
    currency_code: str | None = None,
    receipt_ref: str | None = None,
    limit: int = 50,
) -> PurchaseListOut:
    settings = _settings(request)
    _require_auth(request, settings)
    user = await _owner(session, settings)
    try:
        result = await PurchaseService(session).list_purchases(
            user_id=user.id,
            date_from=date_from,
            date_to=date_to,
            search=search,
            category=category,
            merchant=merchant,
            currency_code=currency_code,
            receipt_ref=receipt_ref,
            limit=limit,
        )
    except ValueError as exc:
        raise _map_value_error(exc) from exc
    return PurchaseListOut(
        purchases=[_to_out(dto) for dto in result.purchases], total_count=result.total_count
    )


@router.get("/purchases/summary", response_model=PurchaseSummaryOut)
async def summarize_purchases(
    request: Request,
    session: Annotated[AsyncSession, Depends(_session)],
    date_from: date | None = None,
    date_to: date | None = None,
    group_by: PurchaseGroupBy = "category",
) -> PurchaseSummaryOut:
    settings = _settings(request)
    _require_auth(request, settings)
    user = await _owner(session, settings)
    try:
        result = await PurchaseService(session).summarize_purchases(
            user_id=user.id, date_from=date_from, date_to=date_to, group_by=group_by
        )
    except ValueError as exc:
        raise _map_value_error(exc) from exc
    return PurchaseSummaryOut(**asdict(result))


@router.get("/purchases/{purchase_id}", response_model=PurchaseOut)
async def get_purchase(
    purchase_id: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(_session)],
) -> PurchaseOut:
    settings = _settings(request)
    _require_auth(request, settings)
    user = await _owner(session, settings)
    try:
        dto = await PurchaseService(session).get_purchase(user_id=user.id, purchase_id=purchase_id)
    except ValueError as exc:
        raise _map_value_error(exc) from exc
    if dto is None:
        raise HTTPException(status_code=404, detail="purchase not found")
    return _to_out(dto)


@router.patch("/purchases/{purchase_id}", response_model=PurchaseOut)
async def update_purchase(
    purchase_id: str,
    payload: PurchaseUpdateIn,
    request: Request,
    session: Annotated[AsyncSession, Depends(_session)],
) -> PurchaseOut:
    settings = _settings(request)
    _require_auth(request, settings)
    user = await _owner(session, settings)
    # Null clears text fields; non-nullable fields must keep a value.
    clearable = {"category", "merchant", "payment_method", "notes", "source", "receipt_ref"}
    fields = {
        key: value
        for key, value in payload.model_dump(exclude_unset=True).items()
        if value is not None or key in clearable
    }
    try:
        dto = await PurchaseService(session).update_purchase(
            user_id=user.id, purchase_id=purchase_id, fields=fields
        )
    except ValueError as exc:
        raise _map_value_error(exc) from exc
    if dto is None:
        raise HTTPException(status_code=404, detail="purchase not found")
    await session.commit()
    return _to_out(dto)


@router.delete("/purchases/{purchase_id}")
async def delete_purchase(
    purchase_id: str,
    request: Request,
    session: Annotated[AsyncSession, Depends(_session)],
) -> dict[str, str]:
    settings = _settings(request)
    _require_auth(request, settings)
    user = await _owner(session, settings)
    try:
        deleted = await PurchaseService(session).delete_purchase(
            user_id=user.id, purchase_id=purchase_id
        )
    except ValueError as exc:
        raise _map_value_error(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="purchase not found")
    await session.commit()
    return {"status": "deleted"}
