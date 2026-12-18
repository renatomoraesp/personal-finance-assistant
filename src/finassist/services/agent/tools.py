import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Any, cast

from finassist.db.models import User
from finassist.repositories.memories import MemoryRepository
from finassist.repositories.purchases import PurchaseGroupBy
from finassist.services.finance import FinanceService
from finassist.services.purchases import PurchaseCreate, PurchaseService
from finassist.services.sync import BackgroundSyncScheduler, SyncService

_REFRESHING_NOTE = (
    " The response carries a `refreshing` flag: when true, a background bank refresh is in "
    "progress and the data may be a few minutes old."
)

_PURCHASE_ITEM_PROPERTIES: dict[str, Any] = {
    "name": {
        "type": "string",
        "description": "Product/item name as free text, faithful to the receipt or message.",
    },
    "category": {
        "type": "string",
        "description": "Free-text category inferred by you, in Portuguese (e.g. Alimentação, "
        "Moradia, Transporte, Saúde, Lazer, Compras). Omit if unsure.",
    },
    "merchant": {"type": "string", "description": "Store/seller name if known. Omit if unsure."},
    "purchase_date": {"type": "string", "format": "date", "description": "ISO date of purchase."},
    "price": {
        "type": "number",
        "description": "Total price paid for this item/entry, as a plain number (no currency "
        "symbol, no thousands separators).",
    },
    "quantity": {"type": "number", "default": 1},
    "currency_code": {
        "type": "string",
        "default": "BRL",
        "description": "3-letter currency code. Omit for BRL purchases.",
    },
    "exchange_rate_to_usd": {
        "type": "number",
        "description": "USD value of 1 unit of currency_code at purchase time. Omit when "
        "unknown — never invent an exchange rate.",
    },
    "payment_method": {
        "type": "string",
        "description": "How it was paid (Pix, cartão de crédito, dinheiro...). Omit if unknown.",
    },
    "notes": {"type": "string", "description": "Extra details. Omit if none."},
    "receipt_ref": {
        "type": "string",
        "description": "Group label shared by items from the same receipt, if useful.",
    },
}

_PURCHASE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "add_purchases",
            "description": (
                "Register one or more purchases in the purchases registry (separate from bank "
                "transactions synced via Pluggy: a registered purchase may also exist as a bank "
                "transaction, but they are not the same record). Use when the user reports "
                "purchases or sends a receipt/photo: extract EVERY item, infer a free-text "
                "Portuguese category for each, and register the whole receipt in one call. "
                "Omit fields you cannot read instead of inventing values."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 100,
                        "items": {
                            "type": "object",
                            "properties": _PURCHASE_ITEM_PROPERTIES,
                            "required": ["name", "price", "purchase_date"],
                            "additionalProperties": False,
                        },
                    }
                },
                "required": ["items"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_purchases",
            "description": (
                "Search the purchases registry (separate from bank transactions). Filter by "
                "date range, free-text search over name/category/merchant/notes/receipt, "
                "category, merchant, currency or receipt_ref. Returns matching entries plus "
                "total_count."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date_from": {"type": "string", "format": "date"},
                    "date_to": {"type": "string", "format": "date"},
                    "search": {"type": "string"},
                    "category": {"type": "string"},
                    "merchant": {"type": "string"},
                    "currency_code": {"type": "string"},
                    "receipt_ref": {"type": "string"},
                    "limit": {"type": "integer", "default": 20, "maximum": 100},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "summarize_purchases",
            "description": (
                "Summarize registered purchases (separate from bank transactions): totals per "
                "group AND per currency — currencies are never summed together. "
                "total_usd_known only covers purchases with a stored exchange rate."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date_from": {"type": "string", "format": "date"},
                    "date_to": {"type": "string", "format": "date"},
                    "group_by": {
                        "type": "string",
                        "enum": ["category", "merchant", "currency", "month"],
                        "default": "category",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_purchase",
            "description": (
                "Correct fields of a registered purchase by its short id (returned when "
                "registering/listing). Only provided fields change."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "purchase_id": {"type": "string"},
                    **_PURCHASE_ITEM_PROPERTIES,
                },
                "required": ["purchase_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_purchase",
            "description": "Delete a registered purchase by its short id.",
            "parameters": {
                "type": "object",
                "properties": {"purchase_id": {"type": "string"}},
                "required": ["purchase_id"],
                "additionalProperties": False,
            },
        },
    },
]


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _opt_date(value: Any) -> date | None:
    return date.fromisoformat(str(value)) if value else None


def _purchase_create_from_item(item: Any) -> PurchaseCreate:
    if not isinstance(item, dict):
        raise ValueError("each purchase item must be an object")
    for required in ("name", "price", "purchase_date"):
        if item.get(required) is None:
            raise ValueError(f"purchase item is missing required field: {required}")
    rate = item.get("exchange_rate_to_usd")
    return PurchaseCreate(
        name=str(item["name"]),
        purchase_date=date.fromisoformat(str(item["purchase_date"])),
        price=_decimal(item["price"]),
        category=_opt_str(item.get("category")),
        merchant=_opt_str(item.get("merchant")),
        quantity=_decimal(item.get("quantity", 1)),
        currency_code=str(item.get("currency_code") or "BRL"),
        exchange_rate_to_usd=_decimal(rate) if rate is not None else None,
        payment_method=_opt_str(item.get("payment_method")),
        notes=_opt_str(item.get("notes")),
        source=_opt_str(item.get("source")) or "agent_tool",
        receipt_ref=_opt_str(item.get("receipt_ref")),
    )


_UPDATE_FIELDS = (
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
)


def _purchase_update_fields(args: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for field in _UPDATE_FIELDS:
        if field not in args:
            continue
        value = args[field]
        if field == "purchase_date":
            fields[field] = date.fromisoformat(str(value))
        elif field in ("price", "quantity", "exchange_rate_to_usd"):
            fields[field] = _decimal(value) if value is not None else None
        else:
            fields[field] = value
    return fields


TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_balances",
            "description": "Return balances for the user's own financial accounts."
            + _REFRESHING_NOTE,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_transactions",
            "description": "List the user's own transactions for an ISO date range."
            + _REFRESHING_NOTE,
            "parameters": {
                "type": "object",
                "properties": {
                    "date_from": {"type": "string", "format": "date"},
                    "date_to": {"type": "string", "format": "date"},
                    "account_type": {"type": "string", "enum": ["BANK", "CREDIT"]},
                    "limit": {"type": "integer", "default": 20, "maximum": 50},
                },
                "required": ["date_from", "date_to"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "summarize_spending",
            "description": "Summarize outflows from the user's own finances." + _REFRESHING_NOTE,
            "parameters": {
                "type": "object",
                "properties": {
                    "date_from": {"type": "string", "format": "date"},
                    "date_to": {"type": "string", "format": "date"},
                    "group_by": {
                        "type": "string",
                        "enum": ["category", "day"],
                        "default": "category",
                    },
                },
                "required": ["date_from", "date_to"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sync_now",
            "description": (
                "Force a bank-data refresh: triggers a new Pluggy synchronization with the "
                "user's bank, then updates the local data. Returns per-item statuses; statuses "
                "like LOGIN_ERROR or WAITING_USER_INPUT mean the user must act in MeuPluggy."
            ),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_fact",
            "description": (
                "Store a durable personal fact the user stated (income, rent, recurring bills, "
                "financial goals, preferences). Use proactively when the user shares lasting "
                "information; do not store one-off questions or transient chatter."
            ),
            "parameters": {
                "type": "object",
                "properties": {"content": {"type": "string"}},
                "required": ["content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_fact",
            "description": (
                "Delete a stored memory when the user asks to forget something. Pass the short "
                "id shown in the memory list."
            ),
            "parameters": {
                "type": "object",
                "properties": {"memory_id": {"type": "string"}},
                "required": ["memory_id"],
                "additionalProperties": False,
            },
        },
    },
    *_PURCHASE_TOOLS,
]


class ToolDispatcher:
    def __init__(
        self,
        finance: FinanceService,
        sync: SyncService,
        scheduler: BackgroundSyncScheduler,
        memories: MemoryRepository,
        purchases: PurchaseService,
        user: User,
    ) -> None:
        self.finance = finance
        self.sync = sync
        self.scheduler = scheduler
        self.memories = memories
        self.purchases = purchases
        self.user = user

    async def dispatch(self, name: str, arguments_json: str) -> str:
        args = json.loads(arguments_json or "{}")
        payload: Any
        if name == "get_balances":
            refreshing = await self.scheduler.kick_if_stale()
            payload = {
                "data": [asdict(row) for row in await self.finance.get_balances()],
                "refreshing": refreshing,
            }
        elif name == "list_transactions":
            refreshing = await self.scheduler.kick_if_stale()
            payload = {
                "data": asdict(
                    await self.finance.list_transactions(
                        date_from=date.fromisoformat(args["date_from"]),
                        date_to=date.fromisoformat(args["date_to"]),
                        account_type=args.get("account_type"),
                        limit=int(args.get("limit", 20)),
                    )
                ),
                "refreshing": refreshing,
            }
        elif name == "summarize_spending":
            refreshing = await self.scheduler.kick_if_stale()
            payload = {
                "data": asdict(
                    await self.finance.summarize_spending(
                        date_from=date.fromisoformat(args["date_from"]),
                        date_to=date.fromisoformat(args["date_to"]),
                        group_by=args.get("group_by", "category"),
                    )
                ),
                "refreshing": refreshing,
            }
        elif name == "sync_now":
            run = await self.sync.sync()
            payload = {"status": run.status, "stats": run.stats}
        elif name == "remember_fact":
            await self.memories.add(user_id=self.user.id, content=args["content"])
            payload = {"status": "saved"}
        elif name == "forget_fact":
            deleted = await self.memories.delete_by_prefix(
                user_id=self.user.id,
                id_prefix=args["memory_id"],
            )
            payload = {"status": "deleted"} if deleted else {"error": "memory not found"}
        elif name in (
            "add_purchases",
            "list_purchases",
            "summarize_purchases",
            "update_purchase",
            "delete_purchase",
        ):
            payload = await self._dispatch_purchase(name, args)
        else:
            payload = {"error": f"Unknown tool: {name}"}
        return json.dumps(payload, default=str, ensure_ascii=False)

    async def _dispatch_purchase(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        # ValueError carries the user-correctable validation message back to the
        # model so it can retry with fixed arguments.
        try:
            if name == "add_purchases":
                items = [_purchase_create_from_item(item) for item in args.get("items", [])]
                if not items:
                    raise ValueError("items must not be empty")
                created = await self.purchases.add_purchases(user_id=self.user.id, items=items)
                return {"data": [asdict(row) for row in created], "count": len(created)}
            if name == "list_purchases":
                list_result = await self.purchases.list_purchases(
                    user_id=self.user.id,
                    date_from=_opt_date(args.get("date_from")),
                    date_to=_opt_date(args.get("date_to")),
                    search=_opt_str(args.get("search")),
                    category=_opt_str(args.get("category")),
                    merchant=_opt_str(args.get("merchant")),
                    currency_code=_opt_str(args.get("currency_code")),
                    receipt_ref=_opt_str(args.get("receipt_ref")),
                    limit=int(args.get("limit", 20)),
                )
                return {"data": asdict(list_result)}
            if name == "summarize_purchases":
                group_by = str(args.get("group_by") or "category")
                if group_by not in ("category", "merchant", "currency", "month"):
                    raise ValueError(f"invalid group_by: {group_by}")
                summary_result = await self.purchases.summarize_purchases(
                    user_id=self.user.id,
                    date_from=_opt_date(args.get("date_from")),
                    date_to=_opt_date(args.get("date_to")),
                    group_by=cast(PurchaseGroupBy, group_by),
                )
                return {"data": asdict(summary_result)}
            if name == "update_purchase":
                updated = await self.purchases.update_purchase(
                    user_id=self.user.id,
                    purchase_id=str(args["purchase_id"]),
                    fields=_purchase_update_fields(args),
                )
                if updated is None:
                    return {"error": "purchase not found"}
                return {"data": asdict(updated)}
            deleted = await self.purchases.delete_purchase(
                user_id=self.user.id, purchase_id=str(args["purchase_id"])
            )
            return {"status": "deleted"} if deleted else {"error": "purchase not found"}
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            return {"error": str(exc)}
