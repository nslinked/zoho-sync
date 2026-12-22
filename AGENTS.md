# Project Instructions

- Always use `python3 bank_transactions.py unpaid-invoices "<customer>"` to check unpaid invoices and possible matching bank deposits. Do not write ad-hoc SQLite queries against `challans.db` for this.
- Use `python3 bank_transactions.py query "<request>"` to search cached bank transactions (supports `last N` up to 10, `deposit`/`withdrawal`, and date ranges).
- Use `python3 sync.py` and `python3 bank_transactions.py sync --force` when refreshing `challans.db` from Zoho.
