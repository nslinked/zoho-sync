# Zoho Sync Cloud — MCP Server for Zoho Books

A cloud-hosted FastAPI + MCP Streamable HTTP server that exposes a strict
allowlist of deterministic Zoho Books tools. Claude connects to the MCP server.
It never connects to Postgres or Zoho Books directly.

```text
[User (Web / Mobile)]
        │ HTTPS (natural language)
        ▼
  [Claude Client]
        │ HTTPS + signed bearer / OAuth 2.0 (MCP Streamable HTTP)
        ▼
[Cloud MCP Server (Python / FastAPI)]  ◄──►  [Postgres DB]
        │                                    (preview tokens,
        │ Zoho OAuth 2.0 REST API            idempotency keys,
        ▼                                    audit logs)
   [Zoho Books]
(System of Record)
```

This folder is a separate cloud project. It does not read or change the local
`challans.db` version in the parent workspace.

## Tools (strict allowlist)

Read tools:

| Tool | Purpose |
| --- | --- |
| `get_item_price` | Item base rate and optional sales pricebook rate. |
| `get_invoice_details` | One invoice with line items and current balance. |
| `list_open_invoices` | Open invoices for a customer, oldest first. Draft, void, and paid invoices are excluded. |
| `get_customer_payments` | Customer payments with optional inclusive date filters. |

Write tools (confirmation gated):

| Tool | Purpose |
| --- | --- |
| `preview_payment(customer_id, amount, payment_date, bank_ref, allow_remainder=false)` | Allocates the amount oldest invoice first, blocks duplicate references/date+amount, stores a draft preview, and returns a short-lived `preview_id` (15-minute TTL). Sends nothing to Zoho Books. |
| `record_payment(preview_id)` | Validates that the preview is unexpired and unused, re-checks current Zoho balances, allocations, and duplicates, then creates the customer payment with `POST /customerpayments`. |

### Payment rules

- Only deposits/payments entered through `preview_payment` are recorded.
- Open invoices must have balance > 0, must not be `draft` or `void`, and must be
  dated on or before `payment_date`.
- Amount is applied oldest invoice first, sorted by invoice date, invoice
  number, then invoice id.
- If the payment amount is larger than all open invoices, preview shows the
  unapplied remainder and stops unless `allow_remainder=true` is passed.
- Duplicate check blocks a payment when a Zoho customer payment already has the
  same reference number, or the same date and amount.
- Preview stores the allocation snapshot. `record_payment` refuses the write with
  `stale_preview` if Zoho balances or allocations changed after the preview.
- A preview can be used once. Reuse returns `preview_already_used`.
- The cloud version creates a Zoho customer payment directly. It does not
  categorize an existing uncategorized bank-feed row the way the earlier local
  tool did.

## State and safety (Postgres)

The service applies `migrations/001_init.sql` on startup.

- `payment_previews`: hashed preview tokens (raw token is never stored), status,
  TTL, allocation snapshot, customer/amount/date/bank reference, idempotency key.
- Unique partial index on active `(customer_id, lower(bank_ref))` prevents two
  active previews or recorded payments for the same customer and bank reference.
- `recorded_payments`: unique `preview_id`, unique `idempotency_key`, and unique
  active `lower(bank_ref)` prevent double-posting. Failed attempts do not block a
  fresh preview.
- `audit_logs`: request/response audit trail with actor, tool, outcome, error
  code, and duration. A trigger makes `audit_logs` append-only (updates and
  deletes raise an exception). Preview tokens and secrets are redacted before
  they are written to the audit log.
- `record_payment` claims a preview in a transaction with `SELECT ... FOR UPDATE`
  before calling Zoho. If Zoho returns an ambiguous network/5xx result, the
  service looks up the customer payments by bank reference and date before
  deciding whether the write succeeded. If Zoho rejects the payment, the preview
  is marked failed and a new preview is needed.

## Project layout

```text
zoho_sync_cloud/
├── app/
│   ├── main.py          FastAPI app, health checks, MCP mount, lifespan
│   ├── mcp_adapter.py   MCP allowlist tools, validation, audit wrapper
│   ├── service.py       Payment preview/record rules and allocation logic
│   ├── zoho.py          Zoho Books REST client and token refresh
│   ├── repository.py    Postgres repository
│   ├── auth.py          Signed JWT bearer creation and verification
│   ├── schemas.py       Pydantic request validation
│   ├── config.py        Environment settings
│   └── errors.py        Typed application errors
├── migrations/001_init.sql
├── scripts/mint_token.py
├── tests/
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

## Local run

1. Copy the environment file and fill in the Zoho credentials and a random
   bearer secret:

   ```sh
   cd zoho_sync_cloud
   cp .env.example .env
   openssl rand -hex 32        # use as MCP_JWT_SECRET
   ```

   For local testing set:

   ```env
   ENVIRONMENT=development
   MCP_JWT_ISSUER=http://localhost:8000
   MCP_RESOURCE_URL=http://localhost:8000/mcp
   ```

2. Start Postgres and the API. The app container runs the SQL migration on
   startup.

   ```sh
   docker compose up --build
   ```

   Or run Postgres only and start the API on the host:

   ```sh
   docker compose up -d db
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements-dev.txt
   uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

3. Check the service:

   ```sh
   curl http://127.0.0.1:8000/healthz
   curl http://127.0.0.1:8000/readyz
   ```

4. Mint a signed bearer token for a client or local test:

   ```sh
   python scripts/mint_token.py --subject local-test
   ```

   When `AUTH_DISABLED=true`, tokens are not checked. Keep it `false` in
   production.

### Connect an MCP client

MCP endpoint: `https://<your-host>/mcp` (local: `http://127.0.0.1:8000/mcp`).

Send `Authorization: Bearer <token>` and the Streamable HTTP headers. For
example, with MCP Inspector:

```sh
npx @modelcontextprotocol/inspector
```

Choose Streamable HTTP and enter the URL and bearer header. For hosted Claude
connectors that require an OAuth authorization server, front this endpoint with
an OAuth 2.1 provider/proxy or extend `app/auth.py` for your identity provider;
the endpoint already publishes protected-resource metadata when
`MCP_RESOURCE_URL` is set.

### Example flow

1. Claude calls `list_open_invoices(customer_id="...")` or
   `preview_payment(...)`.
2. Claude shows the allocation preview to the user.
3. Only after the user confirms, Claude calls `record_payment(preview_id="prev_...")`.
4. `record_payment` re-checks Zoho, creates the payment, writes audit logs, and
   returns the Zoho payment id.

## Configuration

All settings are environment variables. See `.env.example`.

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres connection string (service only). |
| `ZOHO_DC` | Zoho data center, for example `in`. |
| `ZOHO_ORG_ID` | Zoho Books organization id. |
| `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` | Zoho OAuth credentials. Store as secrets in the cloud host, not in Git. |
| `ZOHO_DEFAULT_DEPOSIT_ACCOUNT_ID` | Optional "Deposit To" bank account id. If empty, Zoho uses its default. |
| `ZOHO_PAYMENT_MODE` | Payment mode sent to Zoho, default `banktransfer`. |
| `PREVIEW_TTL_MINUTES` | Preview lifetime, default 15 minutes. |
| `MCP_JWT_SECRET` | At least 32 characters. Signs bearer tokens. |
| `MCP_JWT_ISSUER`, `MCP_JWT_AUDIENCE`, `MCP_REQUIRED_SCOPE` | JWT claims and required scope (default `mcp:tools`). |
| `MCP_RESOURCE_URL` | Public MCP URL for OAuth protected-resource metadata. |
| `AUTH_DISABLED` | Local testing only. Default `false`. |
| `MCP_STATELESS_HTTP` | Stateless Streamable HTTP for horizontal scaling. |

### Zoho OAuth scopes

Use a least-privilege Zoho Books OAuth client with only read scopes plus
customer-payment create. No delete or admin scope is needed:

- `ZohoBooks.items.READ`
- `ZohoBooks.invoices.READ`
- `ZohoBooks.customerpayments.READ`
- `ZohoBooks.customerpayments.CREATE`
- `ZohoBooks.settings.READ` (only needed for pricebook rate lookup through `get_item_price`)

Issue a refresh token for the organization and save the three values in the
cloud secret manager. The server caches the access token in memory only and
never writes it to disk.

## Tests

```sh
.venv/bin/python -m pytest -q
```

Tests use an in-memory repository and a fake Zoho client. They cover allocation,
remainder handling, duplicate checks, stale-preview re-check, expiry, single-use
preview enforcement, ambiguous-write recovery, bearer auth, tool allowlist, and
the MCP HTTP preview/record flow.

## Production notes

- Put the service behind HTTPS (load balancer or reverse proxy).
- Use managed Postgres with restricted network access and backups.
- Store all Zoho credentials and `MCP_JWT_SECRET` in the host's encrypted secret
  manager. Never commit `.env`.
- Run one or more stateless API replicas; Postgres constraints coordinate
  duplicate and idempotency checks across replicas.
- Apply `migrations/001_init.sql` during deployment if you do not let the app run
  it on startup.
