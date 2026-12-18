import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import String, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from finassist.db.models import Purchase, utc_now

PurchaseGroupBy = Literal["category", "merchant", "currency", "month"]


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PurchaseRepository:
    """DB access for the purchases registry only (no Pluggy data)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        purchase_date: date,
        price: Decimal,
        category: str | None = None,
        merchant: str | None = None,
        quantity: Decimal = Decimal("1"),
        currency_code: str = "BRL",
        exchange_rate_to_usd: Decimal | None = None,
        payment_method: str | None = None,
        notes: str | None = None,
        source: str | None = None,
        receipt_ref: str | None = None,
    ) -> Purchase:
        purchase = Purchase(
            user_id=user_id,
            name=name,
            category=category,
            merchant=merchant,
            purchase_date=purchase_date,
            price=price,
            quantity=quantity,
            currency_code=currency_code,
            exchange_rate_to_usd=exchange_rate_to_usd,
            payment_method=payment_method,
            notes=notes,
            source=source,
            receipt_ref=receipt_ref,
        )
        self.session.add(purchase)
        await self.session.flush()
        return purchase

    async def list_for_user(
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
    ) -> tuple[list[Purchase], int]:
        conditions: list[Any] = [Purchase.user_id == user_id]
        if date_from is not None:
            conditions.append(Purchase.purchase_date >= date_from)
        if date_to is not None:
            conditions.append(Purchase.purchase_date <= date_to)
        if category is not None:
            conditions.append(Purchase.category.ilike(category))
        if merchant is not None:
            conditions.append(Purchase.merchant.ilike(merchant))
        if currency_code is not None:
            conditions.append(Purchase.currency_code == currency_code)
        if receipt_ref is not None:
            conditions.append(Purchase.receipt_ref == receipt_ref)
        if search:
            pattern = f"%{_escape_like(search)}%"
            conditions.append(
                or_(
                    Purchase.name.ilike(pattern, escape="\\"),
                    Purchase.category.ilike(pattern, escape="\\"),
                    Purchase.merchant.ilike(pattern, escape="\\"),
                    Purchase.notes.ilike(pattern, escape="\\"),
                    Purchase.receipt_ref.ilike(pattern, escape="\\"),
                )
            )
        query = (
            select(Purchase)
            .where(*conditions)
            .order_by(Purchase.purchase_date.desc(), Purchase.created_at.desc())
            .limit(limit)
        )
        count_query = select(func.count()).select_from(Purchase).where(*conditions)
        result = await self.session.execute(query)
        count = await self.session.scalar(count_query)
        return list(result.scalars().all()), int(count or 0)

    async def summarize(
        self,
        *,
        user_id: uuid.UUID,
        date_from: date | None,
        date_to: date | None,
        group_by: PurchaseGroupBy,
    ) -> list[tuple[str, str, Decimal, int, Decimal, int]]:
        """Rows of (key, currency, total, count, usd_total_with_rate, count_with_rate)."""
        group_expr: Any
        if group_by == "category":
            group_expr = func.coalesce(Purchase.category, "Sem categoria")
        elif group_by == "merchant":
            group_expr = func.coalesce(Purchase.merchant, "Sem estabelecimento")
        elif group_by == "currency":
            group_expr = Purchase.currency_code
        else:
            group_expr = func.to_char(Purchase.purchase_date, "YYYY-MM")
        conditions: list[Any] = [Purchase.user_id == user_id]
        if date_from is not None:
            conditions.append(Purchase.purchase_date >= date_from)
        if date_to is not None:
            conditions.append(Purchase.purchase_date <= date_to)
        usd_amount = Purchase.price * Purchase.exchange_rate_to_usd
        query = (
            select(
                group_expr.label("key"),
                Purchase.currency_code,
                func.sum(Purchase.price),
                func.count(),
                func.sum(case((Purchase.exchange_rate_to_usd.is_not(None), usd_amount), else_=0)),
                func.count(Purchase.exchange_rate_to_usd),
            )
            .where(*conditions)
            .group_by(group_expr, Purchase.currency_code)
            .order_by(func.sum(Purchase.price).desc())
        )
        result = await self.session.execute(query)
        return [
            (
                str(key),
                str(currency),
                Decimal(total or 0),
                int(count),
                Decimal(usd or 0),
                int(with_rate),
            )
            for key, currency, total, count, usd, with_rate in result.all()
        ]

    async def find_by_prefix(self, *, user_id: uuid.UUID, id_prefix: str) -> list[Purchase]:
        normalized = id_prefix.replace("-", "").lower()
        hex_id = func.replace(cast(Purchase.id, String), "-", "")
        result = await self.session.execute(
            select(Purchase)
            .where(Purchase.user_id == user_id, hex_id.ilike(f"{normalized}%"))
            .order_by(Purchase.created_at.asc())
        )
        return list(result.scalars().all())

    async def get_by_id(self, *, user_id: uuid.UUID, purchase_id: uuid.UUID) -> Purchase | None:
        result = await self.session.execute(
            select(Purchase).where(Purchase.user_id == user_id, Purchase.id == purchase_id)
        )
        return result.scalar_one_or_none()

    async def update(self, purchase: Purchase, fields: dict[str, Any]) -> Purchase:
        for key, value in fields.items():
            setattr(purchase, key, value)
        purchase.updated_at = utc_now()
        await self.session.flush()
        return purchase

    async def delete(self, purchase: Purchase) -> None:
        await self.session.delete(purchase)
        await self.session.flush()
