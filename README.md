# Zoho Challans Sync

Sync Zoho Books delivery challans, invoices, bank transactions, and their line
items into a local SQLite database.

## Requirements

- Python 3.10+
- A Zoho Books organization and OAuth credentials

The script uses Python's standard library. If `certifi` is installed, it uses
its CA certificate bundle; otherwise it uses the system certificate store.

## Configuration

Create a `.env` file in this directory with `ZOHO_DC`, `ZOHO_ORG_ID`,
`ZOHO_CLIENT_ID`, and `ZOHO_CLIENT_SECRET`. Keep this file and the refresh token
private; they are excluded from Git.

If you need to obtain a refresh token, provide a Zoho authorization grant code:

```sh
./get_refresh_token.sh '<grant_code>'
```

The script saves the token to `.refresh_token`.

## Run

```sh
python3 sync.py
```

The sync stores data in `challans.db` next to the script. It uses Zoho Books
read endpoints for document data and the OAuth endpoint to refresh its access
token. The local database is excluded from Git.

## Bank transaction searches

Sync bank transactions once per day:

```sh
python3 bank_transactions.py sync
```

The command skips the API requests if a successful bank sync already ran today.
The first run fetches available transaction history; later runs fetch from 14
days before the previous successful sync through today to pick up new and
recently updated feed entries. Use `--force` to sync again today or `--full` to
refresh all available history.

Zoho's default `/banktransactions` listing leaves out uncategorized bank-feed
entries, so the sync also requests them separately. Categorising a feed entry
leaves the original uncategorized row behind next to the new record; queries
hide that leftover row when a categorized record for the same account, date,
direction, and amount exists, so totals are not double counted.

Searches use only the local database and never call Zoho:

```sh
python3 bank_transactions.py query "show me deposits last week"
python3 bank_transactions.py query "withdrawals from 2026-12-10 to 2026-12-17"
python3 bank_transactions.py query "deposits this week" --account "ICICI"
```

The query command uses the existing local Zoho data and does not request
additional permissions. Run the sync command once per day to refresh its cache.

“Last week” is Monday through Sunday of the previous week; “this week” is
Monday through Sunday of the current week. Explicit dates use `YYYY-MM-DD`.
Bank-feed debit entries are shown as deposits and credit entries as
withdrawals, matching Zoho Books' bank-account view.

To list unpaid invoices for a customer along with possible matching deposits:

```sh
python3 bank_transactions.py unpaid-invoices "Automat"
```

To check customer payment status and the reconciliation column:

```sh
python3 bank_transactions.py reconciliation
python3 bank_transactions.py reconciliation --customer "good luck" --duration 2026
python3 bank_transactions.py query "show me customer payment of automat"
python3 bank_transactions.py query "reconciliation of payment"
```

The command asks for the customer name first, then the duration. Duration accepts a
year (`2026`), `FY 2026-27`, a date, a date range, `this/last year`,
`this/last month`, `this/last week`, or `all`. Payment/reconciliation keywords in
the `query` command open the same flow.

Lookup rules are fixed: only deposits count as payments, ledger balance/ledger
statement rows are excluded, and every significant word of the customer name
must appear in the payee or description (case-insensitive, spaces ignored). The
status is the `reconciliation` column value, or `not set` when it is empty.

The payment table shows `S.No`, `Date`, `Amount (₹)`, `Source`, `Reference`,
`Reconciliation status`, and `Note`. Dates are shown as `4-Dec-2026`, and the
latest transaction is on top. The shown row order is saved locally so the next
step can refer to transactions by S.No. Viewing the table uses no Zoho calls.

## Record selected customer payments in Zoho

After showing the customer payment table, preview the deposits for selected
S.No values, for example `1 to 3` or `1,2,3`:

```sh
python3 bank_transactions.py record "1 to 3"
```

The preview uses 1 customer lookup, 1 open invoice list call, and 1 existing
customer payment list call. It prints the invoices each deposit will pay and
any unapplied remainder. Nothing is sent to Zoho in this step. After you
confirm, add `--apply` to record the same selection:

```sh
python3 bank_transactions.py record "1 to 3" --apply
```

Each payment uses 1 write call and updates the Zoho bank feed and customer
payments. Selected deposits are recorded oldest date first. The local
`reconciliation` column changes from `pending` to `complete` only after Zoho
accepts the payment. If a deposit is larger than all open invoices, preview
shows the unapplied remainder and stops unless `--allow-remainder` is given.

Rules: numbers map only to the last shown table; selected rows must still be
pending uncategorized bank deposits; a duplicate customer payment with the same
reference or the same date and amount blocks the write; open invoices must not
be draft/void, must have a balance, and must be dated on or before the payment
date; the amount is applied oldest invoice first. If one write fails in the
middle, the tool reports the recorded rows and the rows left to retry. After the
next bank sync, the complete status is carried to the new categorized record so
the payment is not counted twice.

`record_payment.py` can also record a single deposit directly by reference:

```sh
python3 record_payment.py --reference S29456136 --customer "good luck"
python3 record_payment.py --reference S29456136 --customer "good luck" --apply
```
