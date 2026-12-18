import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from finassist.db.models import Purchase
from finassist.repositories.purchases import PurchaseGroupBy, PurchaseRepository

MAX_LIST_LIMIT = 100

_TEXT_FIELDS = ("category", "merchant", "payment_method", "notes", "source", "receipt_ref")


@dataclass(frozen=True)
class PurchaseCreate:
    name: str
    purchase_date: date
    price: Decimal
    category: str | None = None
    merchant: str | None = None
    quantity: Decimal = Decimal("1")
    currency_code: str = "BRL"
    exchange_rate_to_usd: Decimal | None = None
    payment_method: str | None = None
    notes: str | None = None
    source: str | None = None
    receipt_ref: str | None = None


@dataclass(frozen=True)
class PurchaseDTO:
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
    # ``price * exchange_rate_to_usd`` when a rate is stored, else None.
    amount_usd: Decimal | None
    payment_method: str | None
    notes: str | None
    source: str | None
    receipt_ref: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PurchaseListDTO:
    purchases: list[PurchaseDTO]
    total_count: int


@dataclass(frozen=True)
class PurchaseSummaryRowDTO:
    key: str
    currency: str
    total: Decimal
    count: int


@dataclass(frozen=True)
class PurchaseSummaryDTO:
    rows: list[PurchaseSummaryRowDTO]
    # Totals are kept per currency and never summed across currencies.
    totals_by_currency: dict[str, Decimal]
    # Sum over purchases that carry an exchange rate, converted to USD.
    total_usd_known: Decimal
    with_exchange_rate_count: int
    without_exchange_rate_count: int


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _normalize_currency(value: str) -> str:
    currency = value.strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError(f"invalid currency_code: {value!r} (expected a 3-letter code like BRL)")
    return currency


def _validate_create(item: PurchaseCreate) -> PurchaseCreate:
    updates: dict[str, Any] = {
        "name": item.name.strip(),
        "currency_code": _normalize_currency(item.currency_code),
    }
    for field in _TEXT_FIELDS:
        updates[field] = _clean_text(getattr(item, field))
    normalized = replace(item, **updates)
    if not normalized.name:
        raise ValueError("purchase name must not be blank")
    if normalized.price < 0:
        raise ValueError("purchase price must not be negative")
    if normalized.quantity <= 0:
        raise ValueError("purchase quantity must be positive")
    if normalized.exchange_rate_to_usd is not None and normalized.exchange_rate_to_usd <= 0:
        raise ValueError("exchange_rate_to_usd must be positive")
    return normalized


def _to_dto(purchase: Purchase) -> PurchaseDTO:
    amount_usd = None
    if purchase.exchange_rate_to_usd is not None:
        amount_usd = purchase.price * purchase.exchange_rate_to_usd
    return PurchaseDTO(
        id=str(purchase.id),
        short_id=purchase.id.hex[:8],
        name=purchase.name,
        category=purchase.category,
        merchant=purchase.merchant,
        purchase_date=purchase.purchase_date,
        price=purchase.price,
        quantity=purchase.quantity,
        currency_code=purchase.currency_code,
        exchange_rate_to_usd=purchase.exchange_rate_to_usd,
        amount_usd=amount_usd,
        payment_method=purchase.payment_method,
        notes=purchase.notes,
        source=purchase.source,
        receipt_ref=purchase.receipt_ref,
        created_at=purchase.created_at,
        updated_at=purchase.updated_at,
    )


class PurchaseService:
    """Purchases registry: detailed entries registered manually or by an LLM.

    This is intentionally *not* part of ``FinanceService``: purchases are a
    separate registry from Pluggy bank transactions, even when the same spend
    also appears in bank data. Totals are never merged across registries or
    across currencies.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.purchases = PurchaseRepository(session)

    async def add_purchases(
        self, *, user_id: uuid.UUID, items: list[PurchaseCreate]
    ) -> list[PurchaseDTO]:
        # Validate the whole batch first: a receipt registers all items or none.
        normalized = [_validate_create(item) for item in items]
        created = [
            await self.purchases.add(user_id=user_id, **_create_kwargs(item)) for item in normalized
        ]
        return [_to_dto(purchase) for purchase in created]

    async def list_purchases(
        self,
        *,
        user_id: uuid.UUID,
        date_from: date | None = None,
        date_to: date | None = None,
        search: str | None = None,
        category: str | None = None,
        merchant: str | None = None,
        currency_code: str | None = None,
        receipt_ref: str | None = None,
        limit: int = 50,
    ) -> PurchaseListDTO:
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("date_from must not be after date_to")
        rows, total = await self.purchases.list_for_user(
            user_id=user_id,
            date_from=date_from,
            date_to=date_to,
            search=search,
            category=_clean_text(category),
            merchant=_clean_text(merchant),
            currency_code=_normalize_currency(currency_code) if currency_code else None,
            receipt_ref=_clean_text(receipt_ref),
            limit=max(1, min(limit, MAX_LIST_LIMIT)),
        )
        return PurchaseListDTO(purchases=[_to_dto(row) for row in rows], total_count=total)

    async def summarize_purchases(
        self,
        *,
        user_id: uuid.UUID,
        date_from: date | None = None,
        date_to: date | None = None,
        group_by: PurchaseGroupBy = "category",
    ) -> PurchaseSummaryDTO:
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("date_from must not be after date_to")
        raw_rows = await self.purchases.summarize(
            user_id=user_id, date_from=date_from, date_to=date_to, group_by=group_by
        )
        rows: list[PurchaseSummaryRowDTO] = []
        totals: dict[str, Decimal] = {}
        total_usd_known = Decimal("0")
        with_rate = 0
        total_items = 0
        for key, currency, total, count, usd_total, with_rate_count in raw_rows:
            rows.append(PurchaseSummaryRowDTO(key=key, currency=currency, total=total, count=count))
            totals[currency] = totals.get(currency, Decimal("0")) + total
            total_usd_known += usd_total
            with_rate += with_rate_count
            total_items += count
        return PurchaseSummaryDTO(
            rows=rows,
            totals_by_currency=totals,
            total_usd_known=total_usd_known,
            with_exchange_rate_count=with_rate,
            without_exchange_rate_count=total_items - with_rate,
        )

    async def get_purchase(self, *, user_id: uuid.UUID, purchase_id: str) -> PurchaseDTO | None:
        purchase = await self._resolve(user_id, purchase_id)
        return _to_dto(purchase) if purchase is not None else None

    async def update_purchase(
        self, *, user_id: uuid.UUID, purchase_id: str, fields: dict[str, Any]
    ) -> PurchaseDTO | None:
        purchase = await self._resolve(user_id, purchase_id)
        if purchase is None:
            return None
        normalized = _validate_update(fields)
        return _to_dto(await self.purchases.update(purchase, normalized))

    async def delete_purchase(self, *, user_id: uuid.UUID, purchase_id: str) -> bool:
        purchase = await self._resolve(user_id, purchase_id)
        if purchase is None:
            return False
        await self.purchases.delete(purchase)
        return True

    async def _resolve(self, user_id: uuid.UUID, purchase_id: str) -> Purchase | None:
        cleaned = purchase_id.strip()
        try:
            by_id = await self.purchases.get_by_id(user_id=user_id, purchase_id=uuid.UUID(cleaned))
        except ValueError:
            by_id = None
        if by_id is not None:
            return by_id
        matches = await self.purchases.find_by_prefix(user_id=user_id, id_prefix=cleaned)
        if len(matches) > 1:
            raise ValueError(f"ambiguous purchase id: {purchase_id}")
        return matches[0] if matches else None


def _create_kwargs(item: PurchaseCreate) -> dict[str, Any]:
    return {
        "name": item.name,
        "purchase_date": item.purchase_date,
        "price": item.price,
        "category": item.category,
        "merchant": item.merchant,
        "quantity": item.quantity,
        "currency_code": item.currency_code,
        "exchange_rate_to_usd": item.exchange_rate_to_usd,
        "payment_method": item.payment_method,
        "notes": item.notes,
        "source": item.source,
        "receipt_ref": item.receipt_ref,
    }


def _validate_update(fields: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "name",
        "category",
        "merchant",
        "purchase_date",
        "price",
        "quantity",
        "currency_code",
        "exchange_rate_to_usd",
        "payment_method",
        "notes",
        "source",
        "receipt_ref",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unknown purchase field(s): {', '.join(sorted(unknown))}")
    normalized: dict[str, Any] = {}
    for field, value in fields.items():
        if field in _TEXT_FIELDS:
            normalized[field] = _clean_text(value)
        elif field == "name":
            name = str(value).strip()
            if not name:
                raise ValueError("purchase name must not be blank")
            normalized[field] = name
        elif field == "currency_code":
            normalized[field] = _normalize_currency(str(value))
        elif field == "price" and value is not None and Decimal(value) < 0:
            raise ValueError("purchase price must not be negative")
        elif field == "quantity" and value is not None and Decimal(value) <= 0:
            raise ValueError("purchase quantity must be positive")
        elif field == "exchange_rate_to_usd" and value is not None and Decimal(value) <= 0:
            raise ValueError("exchange_rate_to_usd must be positive")
        else:
            normalized[field] = value
    return normalized
