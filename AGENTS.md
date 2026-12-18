# AGENTS.md

AI-native personal finance assistant: a Telegram bot (aiogram) that answers questions about the
user's real financial life in Brazilian Portuguese, using Open Finance data from Pluggy and an LLM
(Gemma 4 26B via OpenRouter) with native tool calling. Async FastAPI monolith, PostgreSQL,
single-user for now.

## Setup & commands

Requires Python 3.13, Poetry 2.x, and Docker (Postgres + testcontainers).

```bash
poetry install                 # deps (dev included)
make db-up                     # start only Postgres via docker compose
make run                       # run the app on the host against dockerized Postgres
make up / make down            # full stack in Docker
make test                      # unit tests only (fast, no Docker)
make test-all                  # full suite incl. integration (needs Docker daemon)
make lint / make fmt           # ruff check / ruff format
make typecheck                 # mypy (strict)
make migrate m="message"       # alembic autogenerate (needs db up)
make db-upgrade                # alembic upgrade head
poetry run pre-commit run --all-files
```

Configuration comes from `.env` (see `.env.example`). Never commit `.env` or print secrets.

## Architecture map

- `src/finassist/core/` — settings (pydantic-settings), structlog config.
- `src/finassist/db/` — SQLAlchemy 2.0 async models, session factory. Migrations in `migrations/`.
- `src/finassist/repositories/` — DB access only; no business logic.
- `src/finassist/services/` — business logic: `sync` (Pluggy → DB), `finance` (queries/aggregations),
  `purchases` (separate purchases registry, disjoint from Pluggy), `agent/` (LLM tool-calling
  loop, tool schemas, pt-BR system prompt).
- `src/finassist/integrations/` — outbound HTTP clients (Pluggy, OpenRouter). Thin, injectable.
- `src/finassist/telegram/` — aiogram bot. Handlers must stay thin: parse → inbox/service → reply.
  `inbox.py` (per-chat debounced batching + serialization), `turns.py` (batch → agent → reply
  orchestration), `rendering.py` (LLM markdown → Telegram entities, chunking, fallbacks).
- `src/finassist/api/` — FastAPI routes (`/healthz`, `/readyz`, `/purchases` registry API);
  the bot runs from app lifespan.

## Code style

- Python 3.13, fully typed; mypy runs `strict`. Don't add `type: ignore` without a reason comment.
- Ruff is the only linter/formatter (line length 100). Run `make fmt` before finishing.
- SQLAlchemy 2.0 style only (`Mapped[...]`, `mapped_column`); async everywhere — no blocking I/O
  in async paths (ruff's ASYNC rules enforce this).
- Money is `Decimal`/`Numeric(14,2)`, never float. Timestamps are timezone-aware UTC; user-facing
  date math uses `settings.timezone` (America/Sao_Paulo).
- Logging via structlog only; no `print`, no stdlib `logging.basicConfig`.
- User-facing bot copy is Brazilian Portuguese; code, comments, and logs are English.

## Domain gotchas

- Pluggy transaction `amount` sign conventions differ by account type. We store `amount` verbatim
  and treat `type` (DEBIT/CREDIT) as the direction authority. All "money out" logic lives in ONE
  place: `services/finance.py`. Never re-derive outflow logic elsewhere.
- Registered purchases (`purchases` table, `services/purchases.py`) are a separate registry from
  Pluggy transactions by design: receipt/manual/agent entries may duplicate a bank spend but are
  never merged into `FinanceService` outflow logic. Totals are per-currency (never summed across
  currencies); USD conversion only where `exchange_rate_to_usd` is stored. The bot registers them
  via the `*_purchases` agent tools (including receipt photos); external agents can use the
  `/purchases` REST API. Photo turns carry the image only on the live LLM turn — persisted
  history keeps text alone.
- Pluggy API keys expire after 2h; the client re-auths lazily. Don't cache clients across settings.
- A sync is a HARD refresh: `PATCH /items/{id}` asks Pluggy to re-sync with the bank, we wait
  (bounded) for the item to leave UPDATING, then pull. Pluggy forbids batch/cron update polling —
  refreshes must stay user-triggered and throttled by the `SYNC_MAX_AGE_MINUTES` staleness gate;
  treat 409 on PATCH as benign (already syncing / too frequent).
- Agent read tools are fire-and-forget: `BackgroundSyncScheduler.kick_if_stale()` answers from
  cache and spawns at most one in-process refresh task; only `/sync` and the `sync_now` tool
  block until the refresh finishes. Don't make read paths await a bank sync.
- Transactions come from `GET /v2/transactions` (cursor pagination via `after`/`next`). The v1
  page-based endpoint is deprecated and is removed after 2026-12-31 — don't reintroduce it.
- `PATCH /items` (bank refresh) is rate-limited to 20/min and user-triggered only — never poll it.
- Free-text and voice messages do NOT run the agent in the handler: they go through
  `ChatInbox.submit()`, which debounces rapid messages (`AGENT_DEBOUNCE_SECONDS`) into ONE agent
  turn per burst and serializes turns per chat. Never reply to the user directly from the text
  handler and never bypass the inbox for conversational input.
- Bot replies are rendered with `rendering.send_markdown()` (Telegram entities, no `parse_mode`);
  don't send raw LLM output with `message.answer()`.
- Conversations are sessions: they expire lazily after `AGENT_SESSION_TTL_MINUTES` of silence and
  `/reset` closes them. There can be many conversation rows per chat — don't assume uniqueness.

## Purchases registry — agent how-to

For agents (in this repo or elsewhere on this server) asked to register or look up detailed
purchases — e.g. items from a receipt photo Renato sends/screenshots. This registry is separate
from Pluggy bank data (see gotcha above): never write to `transactions`/`accounts`, and never
insert into `purchases` with raw SQL — use the REST API (or `PurchaseService`) so validation and
per-user scoping apply.

**Where it runs.** The app runs as the `app` service of this repo's compose stack at
`http://localhost:8000` on this server. Check `GET /readyz`; if down, from the repo root run
`docker compose up -d app` (entrypoint applies migrations). Do not start a second instance
(`make run`) while the compose app is up — two pollers would duplicate Telegram updates.

**Auth/owner.** If `API_TOKEN` is set in `.env`, send `Authorization: Bearer <token>` (or
`X-API-Token`); if unset, the API is open (local/single-user deployment). Never print the token.
Purchases are recorded for the first id in `TELEGRAM_ALLOWED_USER_IDS`, resolved automatically —
no user field in payloads.

**Register a receipt (batch POST — all items or none):**

```bash
curl -s -X POST http://localhost:8000/purchases \
  -H 'Content-Type: application/json' \
  -d '{"items": [
        {"name": "Arroz 5kg", "purchase_date": "2026-11-01", "price": "25.50",
         "category": "Alimentação", "merchant": "Mercado X", "payment_method": "Pix",
         "receipt_ref": "mercado-x-2026-11-01"},
        {"name": "Feijão carioca 1kg", "purchase_date": "2026-11-01", "price": "17.80",
         "quantity": 2, "category": "Alimentação", "merchant": "Mercado X",
         "receipt_ref": "mercado-x-2026-11-01"}
      ]}'
```

Field rules (validation lives in `src/finassist/services/purchases.py`; schemas in
`src/finassist/api/routes.py`):

- `name` (required, free text — keep the receipt wording), `purchase_date` (required, ISO
  `YYYY-MM-DD`; use the receipt date), `price` (required) is the **total paid for that entry**
  (the receipt line total, not a unit price), as a number or numeric string. Responses render
  `Decimal` values as strings — parse them as decimals, never floats/`Decimal` from `float`.
- `category` is free text in pt-BR that **you infer** (`Alimentação`, `Moradia`, `Transporte`,
  `Saúde`, `Lazer`, `Compras`, …) — omit if unsure rather than guessing wildly.
- `merchant`, `payment_method`, `notes`: only fill in what the receipt/message actually shows;
  omit unknowns (blank is stored as NULL). `quantity` defaults to 1 and never changes `price`
  semantics (price stays the entry total).
- `currency_code` defaults to `BRL`; set it (3 letters) for other currencies.
  `exchange_rate_to_usd` is the USD value of **1 unit** of `currency_code` at purchase time —
  omit when unknown, never invent it. `amount_usd` in responses is derived only when a rate
  exists.
- Give every item from one receipt the same free-text `receipt_ref` so they stay groupable.
- Rejected (422, nothing saved): blank name, negative price, `quantity <= 0`, non-positive
  rate, malformed currency/date.

**Query it back (months later):**

- `GET /purchases` with any of `date_from`, `date_to`, `search` (free text over
  name/category/merchant/notes/receipt_ref), `category`, `merchant` (exact, case-insensitive),
  `currency_code`, `receipt_ref`, `limit` (default 50, max 100). Returns `purchases` +
  `total_count`.
- `GET /purchases/summary?date_from=&date_to=&group_by=category|merchant|currency|month` —
  totals are **per currency** (`totals_by_currency`); never sum currencies together, and never
  add purchases to bank-transaction spending. `total_usd_known` covers only entries with a
  stored rate (see `with/without_exchange_rate_count`).
- `GET|PATCH|DELETE /purchases/{id}` accept the full UUID or the `short_id` from responses.
  PATCH sends only changed fields; `null` clears text fields. 404 = not found (or another
  user's), 422 = validation, 401 = missing/invalid token.

**Verify your write:** after POST, `GET /purchases?search=<name fragment>` and confirm
`total_count`, and spot-check `/purchases/summary`. Delete any smoke-test rows you created
(`DELETE` by id), so the registry only holds Renato's real purchases.

**Telegram path:** if Renato sends a receipt photo to the bot instead, the bot's LLM registers
it itself via the `add_purchases`/`list_purchases`/`summarize_purchases`/`update_purchase`/
`delete_purchase` tools — no agent action needed. Executable examples of every call above:
`tests/integration/test_purchases.py`.

## Testing

- Integration tests are the backbone (`tests/integration/`, marked `integration`): real Postgres via
  testcontainers, Alembic migrations applied for real, outbound HTTP mocked with respx at the httpx
  layer. Unit tests cover pure logic and client behavior.
- New behavior needs tests at the same level as the behavior: service logic → integration test
  against the real DB; HTTP client details → unit test with respx.
- `pytest -m "not integration"` must stay green without Docker.

## Committing

- `pre-commit run --all-files` must pass before any commit — this is an invariant, not a suggestion.
- Never commit `.env`, credentials, or generated artifacts. Don't commit unless asked.
