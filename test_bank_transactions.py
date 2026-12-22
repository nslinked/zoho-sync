import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from bank_transactions import (
    bank_direction,
    find_customer_payments,
    find_matching_deposits,
    find_unpaid_invoices,
    format_display_date,
    load_payment_table,
    open_db,
    parse_query,
    parse_selection,
    query_transactions,
    run_payment_status,
    save_payment_table,
    save_transaction,
    sync_bank_transactions,
)


class FakeBooks:
    def __init__(self, invoices=None, payments=None, post_error=None):
        self.calls = []
        self.posts = []
        self.invoices = invoices or []
        self.payments = payments or []
        self.post_error = post_error

    def get(self, endpoint, params):
        self.calls.append((endpoint, params))
        if endpoint == "/contacts":
            return {
                "code": 0,
                "contacts": [{
                    "contact_id": "cust-1",
                    "contact_name": "Goodluck Engineering Co.",
                    "company_name": "Goodluck Engineering Co.",
                }],
                "page_context": {"has_more_page": False},
            }
        if endpoint == "/invoices":
            return {
                "code": 0, "invoices": self.invoices,
                "page_context": {"has_more_page": False},
            }
        if endpoint == "/customerpayments":
            return {
                "code": 0, "customerpayments": self.payments,
                "page_context": {"has_more_page": False},
            }
        raise AssertionError("unexpected GET " + endpoint)

    def post(self, path, payload=None, params=None):
        self.calls.append((path, params))
        self.posts.append((path, payload))
        if self.post_error is not None:
            raise self.post_error
        return {"code": 0, "payment_id": "pay-%d" % len(self.posts)}

    def get_count(self, endpoint):
        return sum(1 for path, _params in self.calls if path == endpoint)


class BankTransactionQueryTests(unittest.TestCase):
    def test_last_week_deposit_range(self):
        filters = parse_query(
            "show me deposit transactions last week",
            today=date(2026, 12, 21),
        )
        self.assertEqual(filters.direction, "deposit")
        self.assertEqual(filters.start_date, date(2026, 12, 14))
        self.assertEqual(filters.end_date, date(2026, 12, 20))

    def test_explicit_date_range(self):
        filters = parse_query(
            "withdrawals from 2026-12-10 to 2026-12-17",
            today=date(2026, 12, 21),
        )
        self.assertEqual(filters.direction, "withdrawal")
        self.assertEqual(filters.start_date, date(2026, 12, 10))
        self.assertEqual(filters.end_date, date(2026, 12, 17))

    def test_rejects_reversed_date_range(self):
        with self.assertRaises(ValueError):
            parse_query("transactions from 2026-12-17 to 2026-12-10")

    def test_maps_bank_account_debit_credit(self):
        self.assertEqual(bank_direction("debit"), "deposit")
        self.assertEqual(bank_direction("credit"), "withdrawal")
        self.assertIsNone(bank_direction(None))

    def test_local_query_returns_cached_deposit_without_api_access(self):
        with TemporaryDirectory() as directory:
            con = open_db(Path(directory) / "test.db")
            try:
                transaction = {
                    "transaction_id": "tx-1",
                    "date": "2026-12-17",
                    "amount": 212773.0,
                    "debit_or_credit": "debit",
                    "status": "uncategorized",
                    "reference_number": "S65477731",
                    "description": "Test deposit",
                }
                save_transaction(con, transaction, "account-1", "ICICI Bank", "2026-12-21T00:00:00")
                con.commit()
                filters = parse_query(
                    "show me deposits from 2026-12-17 to 2026-12-17",
                    today=date(2026, 12, 21),
                )
                rows = query_transactions(con, filters)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["direction"], "deposit")
                self.assertEqual(rows[0]["reference_number"], "S65477731")
            finally:
                con.close()

    def test_uncategorized_twin_hidden_when_categorized_row_exists(self):
        with TemporaryDirectory() as directory:
            con = open_db(Path(directory) / "test.db")
            try:
                feed_row = {
                    "transaction_id": "feed-1",
                    "date": "2026-12-15",
                    "amount": 37701.0,
                    "debit_or_credit": "credit",
                    "status": "uncategorized",
                    "description": "MMT/IMPS/634916642425/5t0UISJRA9iz6mo/GhayasTool",
                }
                categorized_row = {
                    "transaction_id": "tx-1",
                    "date": "2026-12-15",
                    "amount": 37701.0,
                    "debit_or_credit": "credit",
                    "status": "manually_added",
                    "payee": "Ghayas Tools",
                }
                for row in (feed_row, categorized_row):
                    save_transaction(con, row, "account-1", "ICICI Bank", "2026-12-21T00:00:00")
                con.commit()
                filters = parse_query(
                    "withdrawals from 2026-12-15 to 2026-12-15",
                    today=date(2026, 12, 21),
                )
                rows = query_transactions(con, filters)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "manually_added")
            finally:
                con.close()

    def test_sync_skips_all_api_calls_after_success_today(self):
        class UnexpectedApiCall:
            def get(self, *_args, **_kwargs):
                raise AssertionError("same-day sync should not call Zoho")

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.db"
            con = open_db(db_path)
            con.execute(
                """INSERT INTO bank_sync_state
                   (sync_key, last_synced_at, last_sync_date, transaction_count)
                   VALUES (?, ?, ?, ?)""",
                ("bank_transactions", "2026-12-21T09:00:00+05:30", "2026-12-21", 2),
            )
            con.commit()
            con.close()

            with redirect_stdout(StringIO()):
                result = sync_bank_transactions(
                    today=date(2026, 12, 21),
                    api=UnexpectedApiCall(),
                    db_path=db_path,
                )
            self.assertEqual(result, 0)

    def test_sync_fetches_uncategorized_feed_rows(self):
        class FakeApi:
            def __init__(self):
                self.calls = []

            def get(self, endpoint, params):
                self.calls.append((endpoint, params))
                if endpoint == "/bankaccounts":
                    return {
                        "code": 0,
                        "bankaccounts": [{
                            "account_id": "account-1",
                            "account_name": "ICICI Bank",
                            "account_type": "bank",
                            "is_active": True,
                        }],
                        "page_context": {"has_more_page": False},
                    }
                if params.get("status") == "uncategorized":
                    return {
                        "code": 0,
                        "banktransactions": [{
                            "transaction_id": "tx-1",
                            "date": "2026-12-17",
                            "amount": 212773.0,
                            "debit_or_credit": "debit",
                            "status": "uncategorized",
                            "reference_number": "S65477731",
                            "description": "Test deposit",
                        }],
                        "page_context": {"has_more_page": False},
                    }
                return {
                    "code": 0,
                    "banktransactions": [],
                    "page_context": {"has_more_page": False},
                }

        fake_sync = SimpleNamespace(
            DailyLimitReached=type("DailyLimitReached", (Exception,), {}),
            ZohoError=type("ZohoError", (Exception,), {}),
            check_payload=lambda payload, _what: payload,
        )
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.db"
            api = FakeApi()
            with patch.dict("sys.modules", {"sync": fake_sync}), redirect_stdout(StringIO()):
                result = sync_bank_transactions(
                    today=date(2026, 12, 21),
                    api=api,
                    db_path=db_path,
                )
            self.assertEqual(result, 0)
            self.assertTrue(any(
                endpoint == "/banktransactions" and params.get("status") == "uncategorized"
                for endpoint, params in api.calls
            ))
            con = open_db(db_path)
            try:
                row = con.execute(
                    "SELECT direction, reference_number FROM bank_transactions WHERE transaction_id=?",
                    ("tx-1",),
                ).fetchone()
                self.assertEqual(tuple(row), ("deposit", "S65477731"))
            finally:
                con.close()

    def test_last_n_transactions_parsing_and_limit(self):
        filters = parse_query("show me the last 5 deposit transactions")
        self.assertEqual(filters.direction, "deposit")
        self.assertIsNone(filters.start_date)
        self.assertIsNone(filters.end_date)
        self.assertEqual(filters.limit, 5)

        filters_w = parse_query("last 10 withdrawals")
        self.assertEqual(filters_w.direction, "withdrawal")
        self.assertEqual(filters_w.limit, 10)

        with self.assertRaises(ValueError):
            parse_query("last 11 deposits")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            con = open_db(db_path)
            try:
                for i in range(1, 8):
                    save_transaction(
                        con,
                        {
                            "transaction_id": f"dep-{i}",
                            "date": f"2026-12-{10 + i:02d}",
                            "amount": 100.0 * i,
                            "debit_or_credit": "debit",
                            "status": "categorized",
                            "description": f"Deposit {i}",
                        },
                        "acc-1",
                        "ICICI",
                        "2026-12-20T09:00:00",
                    )
                save_transaction(
                    con,
                    {
                        "transaction_id": "wd-1",
                        "date": "2026-12-19",
                        "amount": 50.0,
                        "debit_or_credit": "credit",
                        "status": "categorized",
                        "description": "Withdrawal 1",
                    },
                    "acc-1",
                    "ICICI",
                    "2026-12-20T09:00:00",
                )
                con.commit()

                rows = query_transactions(con, parse_query("last 5 deposit transactions"))
                self.assertEqual(len(rows), 5)
                self.assertEqual(
                    [row["transaction_date"] for row in rows],
                    ["2026-12-17", "2026-12-16", "2026-12-15", "2026-12-14", "2026-12-13"],
                )
                self.assertTrue(all(row["direction"] == "deposit" for row in rows))
            finally:
                con.close()

    def test_unpaid_invoices_and_matching_deposits(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test.db"
            con = open_db(db_path)
            try:
                con.execute(
                    """CREATE TABLE IF NOT EXISTS invoices (
                        id TEXT PRIMARY KEY,
                        number TEXT,
                        date TEXT,
                        due_date TEXT,
                        status TEXT,
                        customer_name TEXT,
                        total REAL,
                        modified TEXT,
                        raw TEXT
                    )"""
                )
                con.execute(
                    """INSERT INTO invoices (id, number, date, due_date, status, customer_name, total)
                       VALUES ('inv-1', 'INV-2026-27-076', '2026-10-27', '2026-12-11', 'overdue',
                               'Automat Industries Private Limited', 216441.50)"""
                )
                con.execute(
                    """INSERT INTO invoices (id, number, date, due_date, status, customer_name, total)
                       VALUES ('inv-2', 'INV-2026-27-070', '2026-10-01', '2026-11-01', 'paid',
                               'Automat Industries Private Limited', 50000.00)"""
                )
                save_transaction(
                    con,
                    {
                        "transaction_id": "dep-match",
                        "date": "2026-12-17",
                        "amount": 212773.00,
                        "debit_or_credit": "debit",
                        "status": "uncategorized",
                        "reference_number": "S65477731",
                        "description": "CMS/ CMS6036431238/AUTOMAT INDUSTRIES PRIVATE LIM",
                    },
                    "acc-1",
                    "ICICI Bank",
                    "2026-12-21T14:34:57",
                )
                save_transaction(
                    con,
                    {
                        "transaction_id": "dep-old",
                        "date": "2026-10-15",
                        "amount": 212773.00,
                        "debit_or_credit": "debit",
                        "status": "uncategorized",
                        "description": "CMS/AUTOMAT INDUSTRIES",
                    },
                    "acc-1",
                    "ICICI Bank",
                    "2026-12-21T14:34:57",
                )
                con.commit()

                unpaid = find_unpaid_invoices(con, "Automat")
                self.assertEqual(len(unpaid), 1)
                self.assertEqual(unpaid[0]["number"], "INV-2026-27-076")

                # Space-insensitive customer matching (e.g. "Good Luck" -> "Goodluck Engineering Co.")
                con.execute(
                    """INSERT INTO invoices (id, number, date, due_date, status, customer_name, total)
                       VALUES ('inv-3', 'INV-2026-27-095', '2026-12-17', '2026-12-31', 'sent',
                               'Goodluck Engineering Co.', 43111.30)"""
                )
                con.commit()
                self.assertEqual(
                    [r["number"] for r in find_unpaid_invoices(con, "Good Luck")],
                    ["INV-2026-27-095"],
                )

                matches = find_matching_deposits(con, unpaid[0])
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0]["reference_number"], "S65477731")
                self.assertEqual(matches[0]["amount"], 212773.00)
            finally:
                con.close()



class CustomerPaymentUpdateTests(unittest.TestCase):
    def _deposit(self, transaction_id, day, amount, reference="", status="uncategorized",
                 payee="", description=""):
        return {
            "transaction_id": transaction_id,
            "date": day,
            "amount": amount,
            "debit_or_credit": "debit",
            "status": status,
            "reference_number": reference,
            "payee": payee,
            "description": description,
        }

    def _db_with_deposits(self, tmpdir, deposits):
        db_path = Path(tmpdir) / "test.db"
        con = open_db(db_path)
        for transaction, reconciliation in deposits:
            save_transaction(con, transaction, "acc-1", "ICICI Bank", "2026-12-21T09:00:00")
            con.execute(
                "UPDATE bank_transactions SET reconciliation=? WHERE transaction_id=?",
                (reconciliation, transaction["transaction_id"]),
            )
        con.commit()
        con.close()
        return db_path

    def test_display_date_format(self):
        self.assertEqual(format_display_date("2026-12-04"), "4-Dec-2026")
        self.assertEqual(format_display_date("2026-10-14"), "14-Oct-2026")

    def test_parse_selection_forms(self):
        self.assertEqual(parse_selection("1 to 3", 5), [1, 2, 3])
        self.assertEqual(parse_selection("1-3", 5), [1, 2, 3])
        self.assertEqual(parse_selection("1,2,3", 5), [1, 2, 3])
        self.assertEqual(parse_selection("record transaction number 2", 5), [2])
        with self.assertRaises(ValueError):
            parse_selection("1 to 6", 5)
        with self.assertRaises(ValueError):
            parse_selection("no numbers", 5)

    def test_payment_table_order_date_format_and_saved_selection(self):
        with TemporaryDirectory() as tmpdir:
            db_path = self._db_with_deposits(tmpdir, [
                (self._deposit("feed-1", "2026-12-04", 314396.0, "S29456136",
                               description="RTGS-GOOD LUCK ENGINEERING"), "pending"),
                (self._deposit("feed-2", "2026-10-14", 167062.0, "S20632786",
                               description="NEFT-GOOD LUCK ENGINEERING"), "complete"),
                (self._deposit("manual-1", "2026-10-14", 167062.0, "",
                               status="manually_added", payee="Goodluck Engineering Co."),
                 "complete"),
            ])
            out = StringIO()
            with redirect_stdout(out):
                result = run_payment_status(
                    customer="good luck", duration="all", db_path=db_path,
                    today=date(2026, 12, 21),
                )
            self.assertEqual(result, 0)
            lines = out.getvalue().splitlines()
            self.assertIn(
                "S.No\tDate\tAmount (₹)\tSource\tReference\tReconciliation status\tNote",
                lines,
            )
            rows = [line for line in lines if line[:1].isdigit()]
            self.assertEqual(rows[0].split("\t")[:6], [
                "1", "4-Dec-2026", "314,396.00", "bank", "S29456136", "pending",
            ])
            self.assertEqual(rows[1].split("\t")[:6], [
                "2", "14-Oct-2026", "167,062.00", "manually_added", "no reference",
                "complete",
            ])
            self.assertEqual(rows[2].split("\t")[:6], [
                "3", "14-Oct-2026", "167,062.00", "bank", "S20632786", "complete",
            ])
            con = open_db(db_path)
            try:
                state = load_payment_table(con)
                self.assertEqual(state["customer"], "good luck")
                self.assertEqual(
                    [row["transaction_id"] for row in state["rows"]],
                    ["feed-1", "manual-1", "feed-2"],
                )
            finally:
                con.close()

    def test_record_preview_minimal_calls_and_apply_updates_local(self):
        from record_payment import run_selection_cli

        with TemporaryDirectory() as tmpdir:
            db_path = self._db_with_deposits(tmpdir, [
                (self._deposit("feed-1", "2026-12-04", 314396.0, "S29456136",
                               description="RTGS-GOOD LUCK ENGINEERING"), "pending"),
            ])
            con = open_db(db_path)
            save_payment_table(con, "good luck", find_customer_payments(con, "good luck"))
            con.close()
            invoices = [{
                "invoice_id": "inv-1", "invoice_number": "INV-084",
                "date": "2026-11-01", "status": "overdue", "balance": 400000.0,
            }]

            preview_api = FakeBooks(invoices=invoices)
            out = StringIO()
            with redirect_stdout(out):
                code = run_selection_cli("1", api=preview_api, db_path=db_path)
            self.assertEqual(code, 0)
            self.assertEqual(preview_api.posts, [])
            self.assertEqual(preview_api.get_count("/contacts"), 1)
            self.assertEqual(preview_api.get_count("/invoices"), 1)
            self.assertEqual(preview_api.get_count("/customerpayments"), 1)
            self.assertIn("Preview: 1 payment(s)", out.getvalue())
            self.assertIn("4-Dec-2026", out.getvalue())
            self.assertIn("DRY RUN only", out.getvalue())

            con = open_db(db_path)
            row = con.execute(
                "SELECT reconciliation FROM bank_transactions WHERE transaction_id='feed-1'"
            ).fetchone()
            con.close()
            self.assertEqual(row["reconciliation"], "pending")

            apply_api = FakeBooks(invoices=invoices)
            out = StringIO()
            with redirect_stdout(out):
                code = run_selection_cli("1", apply=True, api=apply_api, db_path=db_path)
            self.assertEqual(code, 0)
            self.assertEqual(len(apply_api.posts), 1)
            path, payload = apply_api.posts[0]
            self.assertEqual(
                path, "/banktransactions/uncategorized/feed-1/categorize/customerpayments"
            )
            self.assertEqual(payload["amount"], 314396.0)
            self.assertEqual(payload["invoices"], [
                {"invoice_id": "inv-1", "amount_applied": 314396.0},
            ])
            self.assertEqual(apply_api.get_count("/invoices"), 1)
            con = open_db(db_path)
            row = con.execute(
                "SELECT reconciliation FROM bank_transactions WHERE transaction_id='feed-1'"
            ).fetchone()
            con.close()
            self.assertEqual(row["reconciliation"], "complete")

    def test_record_remainder_stops_unless_allowed(self):
        from record_payment import run_selection_cli

        with TemporaryDirectory() as tmpdir:
            db_path = self._db_with_deposits(tmpdir, [
                (self._deposit("feed-1", "2026-12-04", 500.0, "S1",
                               description="GOOD LUCK ENGINEERING"), "pending"),
            ])
            con = open_db(db_path)
            save_payment_table(con, "good luck", find_customer_payments(con, "good luck"))
            con.close()
            invoices = [{
                "invoice_id": "inv-1", "invoice_number": "INV-084",
                "date": "2026-11-01", "status": "overdue", "balance": 300.0,
            }]

            fake = FakeBooks(invoices=invoices)
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), patch("sys.stderr", err):
                code = run_selection_cli("1", apply=True, api=fake, db_path=db_path)
            self.assertEqual(code, 1)
            self.assertEqual(fake.posts, [])
            con = open_db(db_path)
            row = con.execute(
                "SELECT reconciliation FROM bank_transactions WHERE transaction_id='feed-1'"
            ).fetchone()
            con.close()
            self.assertEqual(row["reconciliation"], "pending")

            fake = FakeBooks(invoices=invoices)
            with redirect_stdout(StringIO()):
                code = run_selection_cli(
                    "1", allow_remainder=True, apply=True, api=fake, db_path=db_path,
                )
            self.assertEqual(code, 0)
            self.assertEqual(len(fake.posts), 1)
            self.assertEqual(fake.posts[0][1]["invoices"], [
                {"invoice_id": "inv-1", "amount_applied": 300.0},
            ])

    def test_record_multiple_payments_oldest_first_and_duplicate_block(self):
        from record_payment import run_selection_cli

        with TemporaryDirectory() as tmpdir:
            db_path = self._db_with_deposits(tmpdir, [
                (self._deposit("feed-new", "2026-12-04", 250.0, "S2",
                               description="GOOD LUCK ENGINEERING"), "pending"),
                (self._deposit("feed-old", "2026-11-01", 100.0, "S1",
                               description="GOOD LUCK ENGINEERING"), "pending"),
            ])
            con = open_db(db_path)
            save_payment_table(con, "good luck", find_customer_payments(con, "good luck"))
            con.close()
            invoices = [
                {"invoice_id": "inv-1", "invoice_number": "INV-001",
                 "date": "2026-10-01", "status": "overdue", "balance": 100.0},
                {"invoice_id": "inv-2", "invoice_number": "INV-002",
                 "date": "2026-10-05", "status": "overdue", "balance": 250.0},
            ]

            duplicate_api = FakeBooks(invoices=invoices, payments=[{
                "payment_id": "old-pay", "reference_number": "S2",
                "date": "2026-12-04", "amount": 250.0,
            }])
            err = StringIO()
            with redirect_stdout(StringIO()), patch("sys.stderr", err):
                code = run_selection_cli("1", apply=True, api=duplicate_api, db_path=db_path)
            self.assertEqual(code, 1)
            self.assertEqual(duplicate_api.posts, [])
            self.assertIn("duplicate", err.getvalue().lower())

            fake = FakeBooks(invoices=invoices)
            with redirect_stdout(StringIO()):
                code = run_selection_cli("1,2", apply=True, api=fake, db_path=db_path)
            self.assertEqual(code, 0)
            self.assertEqual(len(fake.posts), 2)
            self.assertIn("/feed-old/", fake.posts[0][0])
            self.assertEqual(fake.posts[0][1]["invoices"], [
                {"invoice_id": "inv-1", "amount_applied": 100.0},
            ])
            self.assertIn("/feed-new/", fake.posts[1][0])
            self.assertEqual(fake.posts[1][1]["invoices"], [
                {"invoice_id": "inv-2", "amount_applied": 250.0},
            ])
            con = open_db(db_path)
            statuses = {
                row["transaction_id"]: row["reconciliation"]
                for row in con.execute(
                    "SELECT transaction_id, reconciliation FROM bank_transactions"
                )
            }
            con.close()
            self.assertEqual(statuses, {"feed-new": "complete", "feed-old": "complete"})

    def test_twin_status_carried_and_categorized_duplicate_hidden(self):
        with TemporaryDirectory() as tmpdir:
            db_path = self._db_with_deposits(tmpdir, [
                (self._deposit("feed-1", "2026-12-04", 314396.0, "S29456136",
                               description="RTGS-GOOD LUCK ENGINEERING"), "complete"),
                (self._deposit("feed-2", "2026-10-14", 167062.0, "S20632786",
                               description="NEFT-GOOD LUCK ENGINEERING"), "complete"),
                (self._deposit("manual-1", "2026-10-14", 167062.0, "",
                               status="manually_added", payee="Goodluck Engineering Co."),
                 "complete"),
            ])
            con = open_db(db_path)
            try:
                save_transaction(con, {
                    "transaction_id": "pay-1",
                    "date": "2026-12-04",
                    "amount": 314396.0,
                    "debit_or_credit": "debit",
                    "status": "categorized",
                    "reference_number": "S29456136",
                    "imported_transaction_id": "feed-1",
                }, "acc-1", "ICICI Bank", "2026-12-21T10:00:00")
                con.commit()
                categorized = con.execute(
                    "SELECT reconciliation FROM bank_transactions WHERE transaction_id='pay-1'"
                ).fetchone()
                self.assertEqual(categorized["reconciliation"], "complete")
                rows = find_customer_payments(con, "good luck")
                self.assertEqual(
                    [row["transaction_id"] for row in rows],
                    ["feed-1", "manual-1", "feed-2"],
                )
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
