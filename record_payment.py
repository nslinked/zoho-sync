#!/usr/bin/env python3
"""Preview and record pending bank deposits as customer payments in Zoho Books.

Route A: categorize the existing uncategorized bank feed transaction as a
customer payment. Nothing is written unless --apply is given.

Rules:
- Selected rows must be pending uncategorized deposits from the last shown
  customer payment table.
- The customer must match exactly one Zoho Books customer.
- Open invoices must have balance > 0, must not be draft/void, and must be
  dated on or before the payment date.
- Amount is applied oldest invoice first (date, then invoice number), and
  selected payments are processed oldest date first.
- If a payment is larger than all open invoices, preview shows the remainder
  and stops unless --allow-remainder is given.
- Refuses to write if a customer payment with the same reference or the same
  date and amount already exists for the customer.
- Zoho API usage per batch: 1 customer lookup, 1 open invoice list, 1 customer
  payment list, then 1 POST per recorded payment.
"""

import argparse
import json
import sqlite3
import sys

from bank_transactions import (
    DB_PATH,
    customer_matches_text,
    format_display_date,
    load_payment_table,
    open_db,
    parse_selection,
    payment_source,
)
from sync import Books, DailyLimitReached, ZohoError, check_payload


class PartialRecordError(Exception):
    def __init__(self, recorded, not_recorded, reason):
        self.recorded = recorded
        self.not_recorded = not_recorded
        self.reason = reason
        super().__init__(
            "Stopped after recording %s. Not recorded: %s. Reason: %s"
            % (
                ", ".join(recorded) if recorded else "nothing",
                ", ".join(not_recorded),
                reason,
            )
        )


def selection_label(row):
    if row.get("sno"):
        return "S.No %d" % row["sno"]
    return "reference %s" % (row.get("reference_number") or row.get("transaction_id"))


def find_local_deposit(con, reference=None, transaction_id=None):
    sql = """SELECT account_id, transaction_id, transaction_date, amount, direction,
                    status, reference_number, description, payee, account_name,
                    reconciliation
             FROM bank_transactions
             WHERE direction = 'deposit'"""
    params = []
    if transaction_id:
        sql += " AND transaction_id = ?"
        params.append(transaction_id)
    if reference:
        sql += " AND reference_number = ?"
        params.append(reference)
    rows = con.execute(sql + " ORDER BY transaction_date DESC", params).fetchall()
    rows = [r for r in rows if (r["status"] or "").lower() == "uncategorized"]
    if len(rows) != 1:
        raise ValueError(
            "Expected one uncategorized local deposit row, found %d. "
            "Use --transaction-id or --reference." % len(rows)
        )
    row = rows[0]
    if (row["reconciliation"] or "").lower() == "complete":
        raise ValueError("This deposit is already marked complete.")
    return row


def find_local_deposit_row(con, reference=None, transaction_id=None):
    row = dict(find_local_deposit(con, reference=reference, transaction_id=transaction_id))
    if row["amount"] is None or float(row["amount"]) <= 0:
        raise ValueError("This deposit has no valid amount.")
    row["sno"] = None
    return row


def select_rows_from_table(con, selection_text, customer=None):
    state = load_payment_table(con)
    if not state or not state["rows"]:
        raise ValueError(
            "No customer payment table is saved yet. "
            "Show the customer payment table first."
        )
    table_customer = state["customer"]
    if customer:
        if not (
            customer_matches_text(customer, table_customer)
            or customer_matches_text(table_customer, customer)
        ):
            raise ValueError(
                "The last shown table is for '%s', not '%s'. Show the table again."
                % (table_customer, customer)
            )
    numbers = parse_selection(selection_text, len(state["rows"]))
    selected = []
    for number in numbers:
        saved = state["rows"][number - 1]
        live = con.execute(
            """SELECT account_id, transaction_id, transaction_date, amount, direction,
                      status, reference_number, description, payee, account_name,
                      reconciliation
               FROM bank_transactions
               WHERE account_id=? AND transaction_id=?""",
            (saved["account_id"], saved["transaction_id"]),
        ).fetchone()
        if live is None:
            raise ValueError(
                "S.No %d is no longer in the local database. Show the table again."
                % number
            )
        row = dict(live)
        if (row.get("direction") or "").lower() != "deposit":
            raise ValueError("S.No %d is not a deposit." % number)
        if (row.get("status") or "").lower() != "uncategorized":
            raise ValueError(
                "S.No %d is not a pending bank feed deposit (source=%s)."
                % (number, payment_source(row))
            )
        if (row.get("reconciliation") or "").strip().lower() == "complete":
            raise ValueError("S.No %d is already complete." % number)
        if row["amount"] is None or float(row["amount"]) <= 0:
            raise ValueError("S.No %d has no valid amount." % number)
        row["sno"] = number
        selected.append(row)
    return table_customer, selected


def resolve_customer(api, customer):
    d = check_payload(
        api.get("/contacts", {"contact_type": "customer", "search_text": customer,
                             "per_page": 200}),
        "contacts",
    )
    matches = [
        c for c in d.get("contacts") or []
        if customer_matches_text(customer, " ".join(
            str(c.get(k) or "") for k in ("contact_name", "company_name")
        ))
    ]
    if len(matches) != 1:
        raise ValueError(
            "Expected exactly one customer match for '%s', found %d."
            % (customer, len(matches))
        )
    return str(matches[0]["contact_id"]), matches[0].get("contact_name")


def fetch_open_invoices(api, customer_id):
    """Fetch open invoices with one list call per page, then filter locally."""
    invoices = []
    page = 1
    while True:
        d = check_payload(
            api.get("/invoices", {
                "customer_id": customer_id, "per_page": 200, "page": page,
            }),
            "invoices",
        )
        invoices.extend(d.get("invoices") or [])
        if not (d.get("page_context") or {}).get("has_more_page"):
            break
        page += 1
    eligible = []
    for inv in invoices:
        status = (inv.get("status") or "").lower()
        if status in ("draft", "void"):
            continue
        if float(inv.get("balance") or 0) <= 0.004:
            continue
        eligible.append(inv)
    eligible.sort(key=lambda i: (
        i.get("date") or "", i.get("invoice_number") or "", str(i.get("invoice_id")),
    ))
    return eligible


def fetch_customer_payments(api, customer_id):
    payments = []
    page = 1
    while True:
        d = check_payload(
            api.get("/customerpayments", {
                "customer_id": customer_id, "per_page": 200, "page": page,
            }),
            "customerpayments",
        )
        payments.extend(d.get("customerpayments") or [])
        if not (d.get("page_context") or {}).get("has_more_page"):
            break
        page += 1
    return payments


def working_invoices(invoices):
    return [
        {
            "invoice_id": str(inv["invoice_id"]),
            "invoice_number": inv.get("invoice_number"),
            "date": inv.get("date"),
            "balance": round(float(inv.get("balance") or 0), 2),
        }
        for inv in invoices
    ]


def allocate(amount, invoices):
    remaining = round(float(amount), 2)
    applications = []
    for inv in invoices:
        if remaining <= 0.004:
            break
        balance = round(float(inv.get("balance") or 0), 2)
        if balance <= 0.004:
            continue
        applied = min(remaining, balance)
        applications.append({
            "invoice_id": str(inv["invoice_id"]),
            "invoice_number": inv.get("invoice_number"),
            "date": inv.get("date"),
            "balance": balance,
            "amount_applied": round(applied, 2),
        })
        remaining -= applied
    return applications, round(remaining, 2)


def find_duplicate_payment(payments, payment_date, amount, reference):
    for payment in payments:
        same_ref = bool(reference) and payment.get("reference_number") == reference
        same_money = (
            (payment.get("date") or "")[:10] == payment_date
            and abs(float(payment.get("amount") or 0) - float(amount)) < 0.01
        )
        if same_ref or same_money:
            return str(payment.get("payment_id") or "unknown")
    return None


def check_duplicate_payment(api, customer_id, payment_date, amount, reference):
    payments = fetch_customer_payments(api, customer_id)
    duplicate = find_duplicate_payment(payments, payment_date, amount, reference)
    if duplicate:
        raise ValueError(
            "Duplicate check failed: customer payment %s already has "
            "reference/date/amount matching this deposit." % duplicate
        )


def build_payload(row, customer_id, applications):
    return {
        "customer_id": customer_id,
        "account_id": str(row["account_id"]),
        "payment_mode": "Bank Transfer",
        "amount": float(row["amount"]),
        "date": row["transaction_date"],
        "reference_number": row.get("reference_number"),
        "description": "Customer payment recorded from bank deposit %s"
                       % (row.get("reference_number") or row["transaction_id"]),
        "invoices": [
            {
                "invoice_id": app["invoice_id"],
                "amount_applied": app["amount_applied"],
            }
            for app in applications
        ],
    }


def build_plan(rows, open_invoices, existing_payments, allow_remainder=False):
    """Build the oldest-first allocation plan for every selected deposit."""
    ordered = sorted(rows, key=lambda r: (
        r.get("transaction_date") or "", str(r.get("transaction_id") or ""),
    ))
    balances = working_invoices(open_invoices)
    plans = []
    for row in ordered:
        label = selection_label(row)
        reference = row.get("reference_number") or ""
        duplicate = find_duplicate_payment(
            existing_payments, row["transaction_date"], row["amount"], reference
        )
        if duplicate:
            raise ValueError(
                "%s: duplicate check failed: customer payment %s already has a "
                "matching reference/date/amount." % (label, duplicate)
            )
        for earlier in plans:
            other = earlier["row"]
            same_ref = reference and (other.get("reference_number") or "") == reference
            same_money = (
                other["transaction_date"] == row["transaction_date"]
                and abs(float(other["amount"]) - float(row["amount"])) < 0.01
            )
            if same_ref or same_money:
                raise ValueError(
                    "%s: has the same reference or date and amount as %s. "
                    "Select only one of them." % (label, selection_label(other))
                )
        eligible = [
            inv for inv in balances
            if (inv.get("date") or "") <= row["transaction_date"]
        ]
        applications, remaining = allocate(row["amount"], eligible)
        if not applications:
            raise ValueError(
                "%s: no open invoices dated on or before %s to apply this payment to."
                % (label, format_display_date(row["transaction_date"]))
            )
        if remaining > 0.004 and not allow_remainder:
            raise ValueError(
                "%s: amount is larger than all open invoices. Unapplied remainder is "
                "₹%s. Use --allow-remainder to record it with the remainder."
                % (label, "{:,.2f}".format(remaining))
            )
        for app in applications:
            for inv in balances:
                if inv["invoice_id"] == app["invoice_id"]:
                    inv["balance"] = round(inv["balance"] - app["amount_applied"], 2)
                    break
        plans.append({
            "row": row,
            "applications": applications,
            "remaining": remaining,
            "customer_id": None,
        })
    return plans


def print_plan(customer_name, customer_id, plans):
    print("\nPreview: %d payment(s) to record in Zoho Books for %s (%s)" % (
        len(plans), customer_name, customer_id,
    ))
    for plan in plans:
        row = plan["row"]
        print("\n%s | %s | ₹%s | reference %s | account %s" % (
            selection_label(row),
            format_display_date(row["transaction_date"]),
            "{:,.2f}".format(row["amount"]),
            row.get("reference_number") or "no reference",
            row.get("account_name") or row.get("account_id"),
        ))
        print("  Invoices (oldest first):")
        for app in plan["applications"]:
            print("    %s | %s | balance ₹%s | apply ₹%s" % (
                app["invoice_number"],
                format_display_date(app["date"]),
                "{:,.2f}".format(app["balance"]),
                "{:,.2f}".format(app["amount_applied"]),
            ))
        print("  Applied total: ₹%s" % "{:,.2f}".format(
            sum(app["amount_applied"] for app in plan["applications"])
        ))
        print("  Unapplied remainder: ₹%s" % "{:,.2f}".format(plan["remaining"]))


def extract_payment_id(result):
    if not isinstance(result, dict):
        return None
    for key in ("payment_id", "transaction_id"):
        if result.get(key):
            return str(result[key])
    for key in ("customerpayment", "customer_payments", "banktransaction"):
        nested = result.get(key)
        if isinstance(nested, dict):
            for id_key in ("payment_id", "transaction_id"):
                if nested.get(id_key):
                    return str(nested[id_key])
    return None


def mark_local_complete(con, row):
    con.execute(
        "UPDATE bank_transactions SET reconciliation='complete' "
        "WHERE account_id=? AND transaction_id=?",
        (row["account_id"], row["transaction_id"]),
    )
    # Keep a categorized twin from an earlier partial sync in step.
    con.execute(
        "UPDATE bank_transactions SET reconciliation='complete' "
        "WHERE account_id=? AND transaction_date=? AND direction='deposit' "
        "AND ABS(COALESCE(amount, 0) - ?) < 0.005 "
        "AND LOWER(COALESCE(status, '')) = 'categorized'",
        (row["account_id"], row["transaction_date"], float(row["amount"])),
    )


def apply_plan(con, plans, api):
    recorded = []
    for index, plan in enumerate(plans):
        row = plan["row"]
        endpoint = "/banktransactions/uncategorized/%s/categorize/customerpayments" % (
            row["transaction_id"]
        )
        payload = build_payload(row, plan["customer_id"], plan["applications"])
        try:
            result = check_payload(
                api.post(endpoint, payload), "categorize/customerpayments"
            )
        except (DailyLimitReached, ZohoError) as exc:
            not_recorded = [selection_label(p["row"]) for p in plans[index:]]
            raise PartialRecordError(recorded, not_recorded, str(exc)) from exc
        payment_id = extract_payment_id(result)
        mark_local_complete(con, row)
        con.commit()
        recorded.append(selection_label(row))
        print("  Recorded %s: Zoho payment id %s" % (
            selection_label(row), payment_id or "unknown",
        ))
    return recorded


def run_record(rows, customer, allow_remainder=False, apply=False, api=None,
               db_path=DB_PATH):
    con = open_db(db_path)
    try:
        if api is None:
            api = Books()
        customer_id, customer_name = resolve_customer(api, customer)
        open_invoices = fetch_open_invoices(api, customer_id)
        existing_payments = fetch_customer_payments(api, customer_id)
        plans = build_plan(rows, open_invoices, existing_payments, allow_remainder)
        for plan in plans:
            plan["customer_id"] = customer_id
        print_plan(customer_name, customer_id, plans)
        if not apply:
            print("\nDRY RUN only. Nothing was sent to Zoho. "
                  "Confirm the preview, then re-run with --apply to record.")
            return 0
        print("\nRecording %d payment(s) in Zoho Books..." % len(plans))
        recorded = apply_plan(con, plans, api)
        print("\nDone. Recorded %d payment(s) and set local reconciliation to complete: %s"
              % (len(recorded), ", ".join(recorded)))
        print("Local cache updated. The next bank sync keeps the complete status.")
        return 0
    finally:
        con.close()


def _print_cli_error(exc):
    if isinstance(exc, DailyLimitReached):
        print("ERROR: Zoho daily API limit reached: %s" % exc, file=sys.stderr)
        return 3
    print("ERROR: %s" % exc, file=sys.stderr)
    return 1


def run_selection_cli(selection_text, customer=None, allow_remainder=False,
                      apply=False, api=None, db_path=DB_PATH):
    try:
        con = open_db(db_path)
        try:
            table_customer, rows = select_rows_from_table(
                con, selection_text, customer=customer
            )
        finally:
            con.close()
        return run_record(
            rows, table_customer, allow_remainder=allow_remainder,
            apply=apply, api=api, db_path=db_path,
        )
    except (PartialRecordError, DailyLimitReached, ZohoError, ValueError, OSError,
            sqlite3.Error) as exc:
        return _print_cli_error(exc)


def run_reference_cli(reference=None, transaction_id=None, customer=None,
                      allow_remainder=False, apply=False, api=None,
                      db_path=DB_PATH):
    try:
        con = open_db(db_path)
        try:
            row = find_local_deposit_row(
                con, reference=reference, transaction_id=transaction_id
            )
        finally:
            con.close()
        return run_record(
            [row], customer, allow_remainder=allow_remainder,
            apply=apply, api=api, db_path=db_path,
        )
    except (PartialRecordError, DailyLimitReached, ZohoError, ValueError, OSError,
            sqlite3.Error) as exc:
        return _print_cli_error(exc)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--selection",
        help="transaction numbers from the last shown table, e.g. '1 to 3' or '1,2,3'",
    )
    parser.add_argument("--transaction-id", help="local Zoho transaction ID of the deposit")
    parser.add_argument("--reference", help="bank reference number of the deposit")
    parser.add_argument("--customer", help="customer name or keyword")
    parser.add_argument("--allow-remainder", action="store_true",
                        help="record even when the amount is larger than all open invoices")
    parser.add_argument("--apply", action="store_true",
                        help="send the payments to Zoho after the preview")
    args = parser.parse_args(argv)

    sources = [bool(args.selection), bool(args.reference), bool(args.transaction_id)]
    if sum(sources) != 1:
        parser.error("Give exactly one of --selection, --reference, or --transaction-id.")
    if args.selection:
        return run_selection_cli(
            args.selection,
            customer=args.customer,
            allow_remainder=args.allow_remainder,
            apply=args.apply,
        )
    if not args.customer:
        parser.error("--customer is required with --reference or --transaction-id.")
    return run_reference_cli(
        reference=args.reference,
        transaction_id=args.transaction_id,
        customer=args.customer,
        allow_remainder=args.allow_remainder,
        apply=args.apply,
    )


if __name__ == "__main__":
    sys.exit(main())
