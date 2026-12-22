#!/usr/bin/env python3
"""Sync bank transactions once per day and query the local SQLite cache."""

import argparse
import json
import re
import sqlite3
import sys
import urllib.error
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "challans.db"
PER_PAGE = 200
SYNC_KEY = "bank_transactions"
OVERLAP_DAYS = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS bank_accounts (
    account_id   TEXT PRIMARY KEY,
    account_name TEXT NOT NULL,
    account_type TEXT,
    active       INTEGER NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_transactions (
    account_id             TEXT NOT NULL,
    transaction_id         TEXT NOT NULL,
    account_name           TEXT NOT NULL,
    transaction_date       TEXT NOT NULL,
    amount                 REAL,
    direction              TEXT,
    debit_or_credit        TEXT,
    status                 TEXT,
    reference_number       TEXT,
    description            TEXT,
    payee                  TEXT,
    imported_transaction_id TEXT,
    currency_code          TEXT,
    raw                    TEXT NOT NULL,
    synced_at              TEXT NOT NULL,
    reconciliation         TEXT,
    PRIMARY KEY (account_id, transaction_id)
);
CREATE INDEX IF NOT EXISTS idx_bank_transactions_date_direction
    ON bank_transactions(transaction_date, direction);
CREATE INDEX IF NOT EXISTS idx_bank_transactions_account_date
    ON bank_transactions(account_id, transaction_date);
CREATE TABLE IF NOT EXISTS bank_sync_state (
    sync_key          TEXT PRIMARY KEY,
    last_synced_at    TEXT NOT NULL,
    last_sync_date    TEXT NOT NULL,
    transaction_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS payment_table_state (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    created_at TEXT NOT NULL,
    customer   TEXT NOT NULL,
    rows       TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class QueryFilters:
    direction: str | None
    start_date: date | None
    end_date: date | None
    limit: int | None = None


class BankSyncError(Exception):
    pass


def open_db(path=DB_PATH):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    columns = {row[1] for row in con.execute("PRAGMA table_info(bank_transactions)")}
    if "reconciliation" not in columns:
        con.execute("ALTER TABLE bank_transactions ADD COLUMN reconciliation TEXT")
    con.commit()
    return con


PAYMENT_TABLE_COLUMNS = (
    "account_id", "account_name", "transaction_id", "transaction_date", "amount",
    "direction", "status", "reference_number", "description", "payee",
    "reconciliation",
)


def format_display_date(value):
    """Format an ISO date like 2026-12-04 as 4-Dec-2026."""
    if value is None or value == "":
        return ""
    text = str(value)
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        return text
    return "%d-%s-%d" % (day.day, day.strftime("%b"), day.year)


def save_payment_table(con, customer, rows):
    stored = [
        {key: row[key] for key in PAYMENT_TABLE_COLUMNS}
        for row in rows
    ]
    con.execute(
        """INSERT INTO payment_table_state (id, created_at, customer, rows)
           VALUES (1, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               created_at=excluded.created_at,
               customer=excluded.customer,
               rows=excluded.rows""",
        (datetime.now().astimezone().isoformat(timespec="seconds"), customer,
         json.dumps(stored, ensure_ascii=False)),
    )
    con.commit()


def clear_payment_table(con):
    con.execute("DELETE FROM payment_table_state WHERE id=1")
    con.commit()


def load_payment_table(con):
    row = con.execute(
        "SELECT created_at, customer, rows FROM payment_table_state WHERE id=1"
    ).fetchone()
    if not row:
        return None
    return {
        "created_at": row["created_at"],
        "customer": row["customer"],
        "rows": json.loads(row["rows"]),
    }


def parse_selection(text, row_count=None):
    """Parse transaction numbers like '1 to 3' or '1,2,3' into sorted numbers."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("Give at least one transaction number from the table.")
    cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", raw)
    selected = []
    range_re = re.compile(r"(\d+)\s*(?:to|through|-|\u2013|\u2014)\s*(\d+)", re.IGNORECASE)
    for match in range_re.finditer(cleaned):
        first, last = int(match.group(1)), int(match.group(2))
        if first > last:
            first, last = last, first
        selected.extend(range(first, last + 1))
    cleaned = range_re.sub(" ", cleaned)
    for token in re.findall(r"\d+", cleaned):
        selected.append(int(token))
    if not selected:
        raise ValueError("No transaction numbers found in '%s'." % raw)
    ordered = sorted(set(selected))
    if any(number < 1 for number in ordered):
        raise ValueError("Transaction numbers start at 1.")
    if row_count is not None:
        bad = [number for number in ordered if number > row_count]
        if bad:
            raise ValueError(
                "Transaction number(s) %s are not in the last shown table (1 to %d)."
                % (", ".join(str(number) for number in bad), row_count)
            )
    return ordered


def parse_query(text, today=None):
    today = today or date.today()
    lowered = text.lower()

    has_deposit = re.search(r"\bdeposits?\b", lowered) is not None
    has_withdrawal = re.search(r"\bwithdrawals?\b|\bwithdraw\b", lowered) is not None
    if has_deposit and has_withdrawal:
        direction = None
    elif has_deposit:
        direction = "deposit"
    elif has_withdrawal:
        direction = "withdrawal"
    else:
        direction = None

    limit_match = re.search(r"\blast\s+(\d+)\b", lowered)
    limit = int(limit_match.group(1)) if limit_match else None
    if limit is not None and not (1 <= limit <= 10):
        raise ValueError("You can request between 1 and 10 recent transactions.")

    start_date = None
    end_date = None
    if re.search(r"\b(last|previous) week\b", lowered):
        this_monday = today - timedelta(days=today.weekday())
        start_date = this_monday - timedelta(days=7)
        end_date = this_monday - timedelta(days=1)
    elif re.search(r"\bthis week\b", lowered):
        start_date = today - timedelta(days=today.weekday())
        end_date = start_date + timedelta(days=6)
    else:
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text)
        if len(dates) == 1:
            start_date = end_date = date.fromisoformat(dates[0])
        elif len(dates) == 2:
            start_date, end_date = (date.fromisoformat(value) for value in dates)
        elif limit is None:
            raise ValueError(
                "Use 'last 5' (up to 10), 'last week', 'this week', a date (YYYY-MM-DD), "
                "or a date range such as 'from 2026-12-01 to 2026-12-15'."
            )

    if start_date and end_date and end_date < start_date:
        raise ValueError("The end date must be on or after the start date.")
    return QueryFilters(direction, start_date, end_date, limit)


def bank_direction(debit_or_credit):
    side = (debit_or_credit or "").lower()
    if side == "debit":
        return "deposit"
    if side == "credit":
        return "withdrawal"
    return None


def save_account(con, account, synced_at):
    account_id = str(account["account_id"])
    con.execute(
        "INSERT INTO bank_accounts (account_id, account_name, account_type, active, updated_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(account_id) DO UPDATE SET "
        "account_name=excluded.account_name, account_type=excluded.account_type, "
        "active=excluded.active, updated_at=excluded.updated_at",
        (account_id, account.get("account_name") or account_id,
         account.get("account_type"), int(bool(account.get("is_active"))), synced_at),
    )


def save_transaction(con, transaction, account_id, account_name, synced_at):
    transaction_id = transaction.get("transaction_id")
    transaction_date = transaction.get("date")
    if not transaction_id or not transaction_date:
        raise ValueError("Bank transaction is missing transaction_id or date.")

    con.execute(
        """INSERT INTO bank_transactions (
            account_id, transaction_id, account_name, transaction_date, amount,
            direction, debit_or_credit, status, reference_number, description,
            payee, imported_transaction_id, currency_code, raw, synced_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, transaction_id) DO UPDATE SET
            account_name=excluded.account_name,
            transaction_date=excluded.transaction_date,
            amount=excluded.amount,
            direction=excluded.direction,
            debit_or_credit=excluded.debit_or_credit,
            status=excluded.status,
            reference_number=excluded.reference_number,
            description=excluded.description,
            payee=excluded.payee,
            imported_transaction_id=excluded.imported_transaction_id,
            currency_code=excluded.currency_code,
            raw=excluded.raw,
            synced_at=excluded.synced_at""",
        (
            account_id, str(transaction_id), account_name, transaction_date,
            transaction.get("amount"), bank_direction(transaction.get("debit_or_credit")),
            transaction.get("debit_or_credit"), transaction.get("status"),
            transaction.get("reference_number"), transaction.get("description"),
            transaction.get("payee"), transaction.get("imported_transaction_id"),
            transaction.get("currency_code"),
            json.dumps(transaction, ensure_ascii=False), synced_at,
        ),
    )

    # Categorising a feed deposit creates a new categorized record next to the
    # leftover uncategorized feed row. If that feed row is already marked complete
    # locally, keep the new categorized record complete as well.
    if (transaction.get("status") or "").lower() != "uncategorized":
        direction = bank_direction(transaction.get("debit_or_credit"))
        amount = transaction.get("amount") or 0.0
        twin = con.execute(
            """SELECT 1 FROM bank_transactions
               WHERE account_id=? AND transaction_date=? AND direction=?
                 AND ABS(COALESCE(amount, 0) - ?) < 0.005
                 AND LOWER(COALESCE(status, '')) = 'uncategorized'
                 AND LOWER(COALESCE(reconciliation, '')) = 'complete'
                 AND transaction_id <> ?
               LIMIT 1""",
            (account_id, transaction_date, direction, amount, str(transaction_id)),
        ).fetchone()
        if twin:
            con.execute(
                "UPDATE bank_transactions SET reconciliation='complete' "
                "WHERE account_id=? AND transaction_id=? "
                "AND COALESCE(reconciliation, '') = ''",
                (account_id, str(transaction_id)),
            )


def fetch_all_pages(api, endpoint, params, response_key):
    page = 1
    while True:
        from sync import DailyLimitReached, ZohoError, check_payload

        try:
            response = api.get(endpoint, {**params, "per_page": PER_PAGE, "page": page})
            payload = check_payload(response, endpoint)
        except (DailyLimitReached, ZohoError, urllib.error.URLError) as exc:
            raise BankSyncError(str(exc)) from exc
        rows = payload.get(response_key)
        if not isinstance(rows, list):
            raise ValueError("Zoho response did not contain a %s list." % response_key)
        yield rows
        if not (payload.get("page_context") or {}).get("has_more_page"):
            break
        page += 1


def sync_bank_transactions(force=False, full=False, today=None, api=None, db_path=DB_PATH):
    today = today or date.today()
    con = open_db(db_path)
    try:
        state = con.execute(
            "SELECT last_sync_date FROM bank_sync_state WHERE sync_key=?",
            (SYNC_KEY,),
        ).fetchone()
        if state and state["last_sync_date"] == today.isoformat() and not force and not full:
            print("Bank transactions already synced today; no Zoho API requests made.")
            return 0

        if api is None:
            from sync import Books

            api = Books()

        start_date = None
        if state and not full:
            last_sync_date = date.fromisoformat(state["last_sync_date"])
            start_date = last_sync_date - timedelta(days=OVERLAP_DAYS)

        accounts = []
        for page_rows in fetch_all_pages(api, "/bankaccounts", {}, "bankaccounts"):
            accounts.extend(
                account for account in page_rows
                if account.get("account_type") == "bank" and account.get("is_active")
            )
        if not accounts:
            raise ValueError("Zoho Books returned no active bank accounts.")

        synced_at = datetime.now().astimezone().isoformat(timespec="seconds")
        total_transactions = 0
        unknown_directions = 0
        synced_ids = set()
        for account in accounts:
            account_id = str(account["account_id"])
            account_name = account.get("account_name") or account_id
            save_account(con, account, synced_at)
            for status in (None, "uncategorized"):
                params = {"account_id": account_id}
                if status:
                    params["status"] = status
                if start_date:
                    params["date_start"] = start_date.isoformat()
                params["date_end"] = today.isoformat()
                for page_rows in fetch_all_pages(
                    api, "/banktransactions", params, "banktransactions"
                ):
                    for transaction in page_rows:
                        save_transaction(con, transaction, account_id, account_name, synced_at)
                        transaction_key = (account_id, str(transaction["transaction_id"]))
                        if transaction_key not in synced_ids:
                            synced_ids.add(transaction_key)
                            total_transactions += 1
                        if bank_direction(transaction.get("debit_or_credit")) is None:
                            unknown_directions += 1
                    con.commit()

        con.execute(
            """INSERT INTO bank_sync_state
               (sync_key, last_synced_at, last_sync_date, transaction_count)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(sync_key) DO UPDATE SET
                   last_synced_at=excluded.last_synced_at,
                   last_sync_date=excluded.last_sync_date,
                   transaction_count=excluded.transaction_count""",
            (SYNC_KEY, synced_at, today.isoformat(), total_transactions),
        )
        con.commit()
        print("Synced %d bank transaction record(s) across %d account(s)." %
              (total_transactions, len(accounts)))
        print("Last successful sync: %s" % synced_at)
        if unknown_directions:
            print("Warning: %d record(s) had an unknown debit/credit direction." %
                  unknown_directions)
        return 0
    finally:
        con.close()


def query_transactions(con, filters, account=None):
    # Categorising a feed entry leaves the original uncategorized feed row behind
    # alongside the new record, so hide an uncategorized row when a categorized
    # row for the same movement (account/date/direction/amount) exists.
    sql = """SELECT transaction_date, direction, amount, account_name, status,
                    reference_number, description, payee
             FROM bank_transactions t
             WHERE NOT (
                   t.status = 'uncategorized'
                   AND EXISTS (
                       SELECT 1 FROM bank_transactions c
                       WHERE c.account_id = t.account_id
                         AND c.transaction_date = t.transaction_date
                         AND c.direction = t.direction
                         AND ABS(COALESCE(c.amount, 0) - COALESCE(t.amount, 0)) < 0.005
                         AND COALESCE(c.status, '') <> 'uncategorized'
                         AND c.transaction_id <> t.transaction_id
                   )
               )"""
    params = []
    if filters.start_date and filters.end_date:
        sql += " AND transaction_date BETWEEN ? AND ?"
        params.extend([filters.start_date.isoformat(), filters.end_date.isoformat()])
    if filters.direction:
        sql += " AND direction = ?"
        params.append(filters.direction)
    if account:
        sql += " AND account_name LIKE ? COLLATE NOCASE"
        params.append("%" + account + "%")
    sql += " ORDER BY transaction_date DESC, account_name, transaction_id"
    if filters.limit is not None:
        sql += " LIMIT ?"
        params.append(filters.limit)
    return con.execute(sql, params).fetchall()


def is_record_request(text):
    return re.match(r"\s*(?:please\s+)?(?:record|mark)\b", text or "", re.IGNORECASE) is not None \
        and re.search(r"\d", text or "") is not None


def run_query(request, account=None, db_path=DB_PATH, today=None):
    if is_record_request(request):
        from record_payment import run_selection_cli
        hint = extract_customer_hint(request)
        return run_selection_cli(request, customer=hint, apply=False, db_path=db_path)
    if is_payment_status_request(request):
        hint = extract_customer_hint(request)
        return run_payment_status(customer_default=hint, account=account,
                                  db_path=db_path, today=today)
    filters = parse_query(request, today=today)
    con = open_db(db_path)
    try:
        state = con.execute(
            "SELECT last_synced_at FROM bank_sync_state WHERE sync_key=?",
            (SYNC_KEY,),
        ).fetchone()
        if not state:
            print("No bank transactions are cached yet. Run 'python3 bank_transactions.py sync' first.")
            return 1

        rows = query_transactions(con, filters, account=account)
        direction = filters.direction or "transactions"
        print("%s from %s to %s:" %
              (direction.capitalize(), filters.start_date, filters.end_date))
        if not rows:
            print("No matching bank transactions found.")
        for row in rows:
            amount = "₹{:,.2f}".format(row["amount"]) if row["amount"] is not None else "amount unknown"
            print("%s | %s | %s | %s | %s | %s | %s" % (
                row["transaction_date"], row["direction"] or "unknown direction",
                row["account_name"], amount,
                row["status"] or "status unknown",
                row["reference_number"] or "no reference",
                " ".join(part for part in (row["payee"], row["description"]) if part),
            ))
        print("Local data last synced: %s" % state["last_synced_at"])
        return 0
    finally:
        con.close()


# ------------------------------------------------- customer payment status rules
#
# Deterministic rules for customer payment / reconciliation lookups:
# 1. Only bank deposits (direction = 'deposit') count as customer payments.
# 2. Ledger balance / ledger statement rows are not payments and are excluded.
# 3. Customer match: every significant word of the customer name must appear in
#    payee or description (case-insensitive, spaces ignored).
# 4. Reconciliation status is the local reconciliation column value, or
#    'not set' when the column is empty.

PAYMENT_STATUS_RE = re.compile(
    r"\b(customer\s+payments?|payments?\s+status|payment\s+reconciliation"
    r"|reconciliation|reconcile[ds]?|unreconciled|payments?)\b",
    re.IGNORECASE,
)
PAYMENT_HINT_STOP_WORDS = {
    "show", "me", "my", "please", "check", "the", "customer", "customers",
    "payment", "payments", "status", "reconciliation", "reconcile", "reconciled",
    "unreconciled", "of", "for", "and", "all", "transaction", "transactions",
    "deposit", "deposits", "complete", "completed", "pending", "recorded", "not",
    "record", "mark", "number", "numbers", "selected", "entry", "entries", "into",
    "zoho", "books",
}


def is_payment_status_request(text):
    return PAYMENT_STATUS_RE.search(text or "") is not None


def extract_customer_hint(text):
    cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text or "")
    cleaned = re.sub(r"\bfy\s*\d{4}-\d{2}\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\d+", " ", cleaned)
    words = re.findall(r"[A-Za-z&]+", cleaned)
    words = [w for w in words if w.lower() not in PAYMENT_HINT_STOP_WORDS]
    return " ".join(words) or None


def parse_duration(text, today=None):
    today = today or date.today()
    raw = re.sub(r"\s+", " ", (text or "").strip()).lower()
    if raw in ("", "all", "all time", "everything"):
        return None, None
    raw = re.sub(r"^(from|between)\s+", "", raw)
    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", raw)
    if len(dates) == 2:
        start, end = (date.fromisoformat(d) for d in dates)
        if end < start:
            raise ValueError("The end date must be on or after the start date.")
        return start, end
    if len(dates) == 1:
        day = date.fromisoformat(dates[0])
        return day, day
    fy = re.fullmatch(r"(?:fy|financial\s+year)\s*(\d{4})\s*[-/]\s*(\d{2})", raw)
    if fy:
        start_year = int(fy.group(1))
        end_suffix = int(fy.group(2))
        if end_suffix != (start_year + 1) % 100:
            raise ValueError("Use a financial year like 'FY 2026-27'.")
        return date(start_year, 4, 1), date(start_year + 1, 3, 31)
    if raw == "this week":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    if raw in ("last week", "previous week"):
        this_monday = today - timedelta(days=today.weekday())
        return this_monday - timedelta(days=7), this_monday - timedelta(days=1)
    if raw == "this month":
        first = today.replace(day=1)
        next_month = (first + timedelta(days=32)).replace(day=1)
        return first, next_month - timedelta(days=1)
    if raw == "last month":
        first = today.replace(day=1)
        end = first - timedelta(days=1)
        return end.replace(day=1), end
    if raw == "this year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if raw == "last year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    year_match = re.fullmatch(r"(?:year\s+)?(\d{4})", raw)
    if year_match:
        year = int(year_match.group(1))
        return date(year, 1, 1), date(year, 12, 31)
    raise ValueError(
        "Unknown duration '%s'. Use a year (2026), FY 2026-27, a date "
        "(2026-12-17), a range (2026-04-01 to 2026-12-31), this/last year, "
        "this/last month, this/last week, or all." % text.strip()
    )


def _compact(value):
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def is_ledger_entry(row):
    text = " ".join(
        str(row[key] or "") for key in ("payee", "description", "reference_number")
    ).lower()
    return "ledger balance" in text or "ledger statement" in text


def customer_matches_text(customer, text):
    keywords = customer_keywords(customer)
    if not keywords:
        return False
    haystack = (text or "").lower()
    compact_haystack = _compact(haystack)
    return all(
        kw in haystack or _compact(kw) in compact_haystack
        for kw in keywords
    )


def payment_source(row):
    status = (row["status"] or "").lower()
    if status == "uncategorized":
        return "bank"
    return row["status"] or "unknown"


def find_customer_payments(con, customer, start_date=None, end_date=None, account=None):
    # A categorized record created from a bank feed deposit sits next to the
    # leftover uncategorized feed row for the same movement. Keep the feed row in
    # the payment table and hide that categorized duplicate. Manually added
    # customer payments stay visible as their own rows.
    sql = """SELECT t.account_id, t.transaction_id, t.transaction_date, t.amount,
                    t.direction, t.status, t.reconciliation, t.reference_number,
                    t.description, t.payee, t.account_name
             FROM bank_transactions t
             WHERE t.direction = 'deposit'
               AND NOT (
                   LOWER(COALESCE(t.status, '')) = 'categorized'
                   AND EXISTS (
                       SELECT 1 FROM bank_transactions u
                       WHERE u.account_id = t.account_id
                         AND u.transaction_date = t.transaction_date
                         AND u.direction = t.direction
                         AND ABS(COALESCE(u.amount, 0) - COALESCE(t.amount, 0)) < 0.005
                         AND LOWER(COALESCE(u.status, '')) = 'uncategorized'
                         AND u.transaction_id <> t.transaction_id
                   )
               )"""
    params = []
    if start_date:
        sql += " AND t.transaction_date >= ?"
        params.append(start_date.isoformat())
    if end_date:
        sql += " AND t.transaction_date <= ?"
        params.append(end_date.isoformat())
    if account:
        sql += " AND t.account_name LIKE ? COLLATE NOCASE"
        params.append("%" + account + "%")
    sql += " ORDER BY t.transaction_date DESC, t.status, t.transaction_id"
    rows = con.execute(sql, params).fetchall()
    return [
        row for row in rows
        if not is_ledger_entry(row)
        and customer_matches_text(customer, " ".join(
            str(row[key] or "") for key in ("payee", "description")
        ))
    ]


def _ask(prompt_text, ask):
    try:
        return ask(prompt_text)
    except EOFError:
        raise ValueError("Input ended before a value was given.")


def run_payment_status(customer=None, duration=None, account=None, db_path=DB_PATH,
                       today=None, customer_default=None, ask=input):
    if not customer and customer_default:
        entered = _ask("Customer name [%s]: " % customer_default, ask).strip()
        customer = entered or customer_default
    elif not customer:
        customer = _ask("Customer name: ", ask).strip()
    if not (customer or "").strip():
        raise ValueError("Customer name is required.")
    customer = customer.strip()

    if duration is None:
        prompt_text = (
            "Duration (YYYY, FY 2026-27, YYYY-MM-DD to YYYY-MM-DD, or all) [all]: "
        )
        while True:
            duration = _ask(prompt_text, ask).strip()
            try:
                start_date, end_date = parse_duration(duration or "all", today=today)
                break
            except ValueError as exc:
                print(exc)
    else:
        start_date, end_date = parse_duration(duration, today=today)

    con = open_db(db_path)
    try:
        rows = find_customer_payments(con, customer, start_date, end_date, account)
        period = "%s to %s" % (
            format_display_date(start_date) if start_date else "first date",
            format_display_date(end_date) if end_date else "last date",
        )
        print("Customer payments for '%s' (%s):" % (customer, period))
        if not rows:
            clear_payment_table(con)
            print("No matching customer payments found.")
            return 0
        save_payment_table(con, customer, rows)
        print("S.No\tDate\tAmount (₹)\tSource\tReference\tReconciliation status\tNote")
        totals = {}
        for index, row in enumerate(rows, start=1):
            status = (row["reconciliation"] or "not set").strip().lower()
            amount = row["amount"] or 0.0
            count, total = totals.get(status, (0, 0.0))
            totals[status] = (count + 1, total + amount)
            amount_text = (
                "{:,.2f}".format(row["amount"])
                if row["amount"] is not None else "amount unknown"
            )
            note = " ".join(part for part in (row["payee"], row["description"]) if part)
            print("%d\t%s\t%s\t%s\t%s\t%s\t%s" % (
                index, format_display_date(row["transaction_date"]), amount_text,
                payment_source(row), row["reference_number"] or "no reference", status,
                note or "no note",
            ))
        print("Summary:")
        for status in sorted(totals):
            count, total = totals[status]
            print("  %s: %d row(s), ₹%s" % (status, count, "{:,.2f}".format(total)))
        state = con.execute(
            "SELECT last_synced_at FROM bank_sync_state WHERE sync_key=?",
            (SYNC_KEY,),
        ).fetchone()
        print("Local data last synced: %s" % (state["last_synced_at"] if state else "never"))
        return 0
    finally:
        con.close()


GENERIC_CUSTOMER_WORDS = {
    "private", "limited", "pvt", "ltd", "inc", "llp", "corp", "company", "co", "and", "the", "for",
}


def customer_keywords(customer_name):
    words = re.findall(r"[a-z0-9]+", (customer_name or "").lower())
    keywords = [w for w in words if len(w) >= 3 and w not in GENERIC_CUSTOMER_WORDS]
    return keywords or words[:1]


def find_unpaid_invoices(con, customer):
    normalized = re.sub(r"\s+", "", customer or "")
    return con.execute(
        """SELECT id, number, date, due_date, status, customer_name, total
           FROM invoices
           WHERE REPLACE(customer_name, ' ', '') LIKE ? COLLATE NOCASE
             AND LOWER(COALESCE(status, '')) NOT IN ('paid', 'void', 'draft')
           ORDER BY date ASC, number ASC""",
        ("%" + normalized + "%",),
    ).fetchall()


def find_matching_deposits(con, invoice, account=None, tolerance=0.10):
    total = invoice["total"] or 0.0
    if total <= 0:
        return []
    keywords = customer_keywords(invoice["customer_name"])
    if not keywords:
        return []

    sql = """SELECT transaction_date, direction, amount, account_name, status,
                    reference_number, description, payee
             FROM bank_transactions t
             WHERE direction = 'deposit'
               AND transaction_date >= ?
               AND amount IS NOT NULL
               AND amount >= ?
               AND amount <= ?
               AND NOT (
                   t.status = 'uncategorized'
                   AND EXISTS (
                       SELECT 1 FROM bank_transactions c
                       WHERE c.account_id = t.account_id
                         AND c.transaction_date = t.transaction_date
                         AND c.direction = t.direction
                         AND ABS(COALESCE(c.amount, 0) - COALESCE(t.amount, 0)) < 0.005
                         AND COALESCE(c.status, '') <> 'uncategorized'
                         AND c.transaction_id <> t.transaction_id
                   )
               )"""
    params = [invoice["date"], total * (1.0 - tolerance), total * 1.02]
    if account:
        sql += " AND account_name LIKE ? COLLATE NOCASE"
        params.append("%" + account + "%")

    keyword_clauses = []
    for kw in keywords:
        keyword_clauses.append("(LOWER(COALESCE(description, '')) LIKE ? OR LOWER(COALESCE(payee, '')) LIKE ?)")
        params.extend(["%" + kw + "%", "%" + kw + "%"])
    sql += " AND (" + " OR ".join(keyword_clauses) + ")"

    rows = con.execute(sql, params).fetchall()
    return sorted(rows, key=lambda r: (abs(total - (r["amount"] or 0.0)), r["transaction_date"]))


def run_unpaid_invoices(customer, account=None, db_path=DB_PATH):
    con = open_db(db_path)
    try:
        invoices = find_unpaid_invoices(con, customer)
        if not invoices:
            print("No unpaid invoices found for '%s'." % customer)
            return 0
        for inv in invoices:
            total_str = "₹{:,.2f}".format(inv["total"]) if inv["total"] is not None else "amount unknown"
            print("%s | %s | %s | %s | %s" % (
                inv["number"], inv["date"], inv["status"], inv["customer_name"], total_str
            ))
            matches = find_matching_deposits(con, inv, account=account)
            if not matches:
                print("  No matching deposit found.")
            for m in matches:
                amt_str = "₹{:,.2f}".format(m["amount"]) if m["amount"] is not None else "amount unknown"
                print("  -> Possible deposit: %s | %s | %s | %s | %s" % (
                    m["transaction_date"], amt_str, m["account_name"],
                    m["reference_number"] or "no reference",
                    " ".join(part for part in (m["payee"], m["description"]) if part),
                ))
        return 0
    finally:
        con.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser("sync", help="sync bank transactions from Zoho")
    sync_parser.add_argument("--force", action="store_true",
                             help="sync again even if a successful sync ran today")
    sync_parser.add_argument("--full", action="store_true",
                             help="fetch all available transaction history")

    query_parser = subparsers.add_parser("query", help="search only the local database")
    query_parser.add_argument("request", nargs="+",
                              help="for example: 'show me deposits last week'")
    query_parser.add_argument("--account", help="filter by part of the bank account name")

    payment_parser = subparsers.add_parser(
        "reconciliation",
        aliases=["payments", "customer-payments"],
        help="check customer payment status with the reconciliation column",
    )
    payment_parser.add_argument("--customer", help="customer name or keyword")
    payment_parser.add_argument("--duration", help="year, FY 2026-27, date range, or all")
    payment_parser.add_argument("--account", help="filter by part of the bank account name")

    record_parser = subparsers.add_parser(
        "record",
        help="preview or record selected deposits from the last shown payment table",
    )
    record_parser.add_argument(
        "selection", nargs="+",
        help="transaction numbers from the last table, for example '1 to 3' or '1,2,3'",
    )
    record_parser.add_argument("--customer",
                               help="check that the numbers belong to this customer")
    record_parser.add_argument("--allow-remainder", action="store_true",
                               help="record even when the amount is larger than all open invoices")
    record_parser.add_argument("--apply", action="store_true",
                               help="send the payments to Zoho after the preview")

    unpaid_parser = subparsers.add_parser(
        "unpaid-invoices",
        help="show unpaid invoices for a customer and possible matching deposits",
    )
    unpaid_parser.add_argument("customer", nargs="+", help="customer name or keyword")
    unpaid_parser.add_argument("--account", help="filter by part of the bank account name")
    args = parser.parse_args(argv)

    try:
        if args.command == "sync":
            return sync_bank_transactions(force=args.force, full=args.full)
        if args.command in ("reconciliation", "payments", "customer-payments"):
            return run_payment_status(
                customer=args.customer,
                duration=args.duration,
                account=args.account,
            )
        if args.command == "record":
            from record_payment import run_selection_cli
            return run_selection_cli(
                " ".join(args.selection),
                customer=args.customer,
                allow_remainder=args.allow_remainder,
                apply=args.apply,
            )
        if args.command == "unpaid-invoices":
            return run_unpaid_invoices(" ".join(args.customer), account=args.account)
        return run_query(" ".join(args.request), account=args.account)
    except (BankSyncError, ValueError, sqlite3.Error, OSError, EOFError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
