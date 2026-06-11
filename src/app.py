"""Accounting microservice — general ledger & journal entries."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime
from flask import Flask, request

from shared.health import make_health_blueprint
from shared.responses import success, error

_transactions: list[dict] = [
    {"id": "txn-001", "date": "2024-01-15", "description": "Initial capital",
     "amount": 500000, "type": "credit", "account": "Cash", "accountCode": "1000"},
    {"id": "txn-002", "date": "2024-01-20", "description": "Office rent",
     "amount": 5000, "type": "debit", "account": "Rent Expense", "accountCode": "6000"},
]

_journal_entries: list[dict] = []

# Known account names for codes seeded in _transactions.
_ACCOUNT_NAMES: dict[str, str] = {
    "1000": "Cash",
    "2000": "Accounts Payable",
    "4000": "Revenue",
    "6000": "Rent Expense",
}


def _parse_int(value, default: int, name: str) -> int:
    """Parse a query-param string to int; return 400 error tuple on bad input."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise _BadParam(name)


class _BadParam(Exception):
    """Raised by _parse_int when a query param cannot be coerced to int."""
    def __init__(self, name: str):
        self.name = name


def _validate_journal_entry(data: dict):
    """
    Return an error response tuple if *data* violates double-entry rules,
    or None if validation passes.
    """
    required = ("date", "description")
    missing = [f for f in required if not data.get(f)]
    if missing:
        return error("MISSING_FIELDS",
                     f"Required fields missing: {', '.join(missing)}")

    entries = data.get("entries")
    if not entries or not isinstance(entries, list):
        return error("MISSING_FIELDS", "entries[] must be a non-empty list")

    for i, leg in enumerate(entries):
        if not leg.get("accountCode"):
            return error("MISSING_FIELDS",
                         f"entries[{i}] is missing accountCode")
        debit = leg.get("debit", 0)
        credit = leg.get("credit", 0)
        if debit != 0 and credit != 0:
            return error("INVALID_ENTRY",
                         f"entries[{i}] has both non-zero debit and credit")

    line_debits = sum(leg.get("debit", 0) for leg in entries)
    line_credits = sum(leg.get("credit", 0) for leg in entries)

    if line_debits != line_credits:
        return error("UNBALANCED_ENTRY",
                     f"Entry line items do not balance: "
                     f"sum(debit)={line_debits} != sum(credit)={line_credits}")

    total_debit = data.get("totalDebit", 0)
    total_credit = data.get("totalCredit", 0)

    if total_debit != total_credit:
        return error("UNBALANCED_ENTRY",
                     f"totalDebit ({total_debit}) != totalCredit ({total_credit})")

    if total_debit != line_debits:
        return error("UNBALANCED_ENTRY",
                     f"totalDebit ({total_debit}) disagrees with "
                     f"sum of entry debits ({line_debits})")

    return None


def _build_ledger() -> list[dict]:
    """
    Materialise the general ledger from seeded transactions + posted journal
    entries. Returns a list of account dicts sorted by account code.
    """
    # Seed from _transactions (each has a single debit or credit amount).
    balances: dict[str, int] = {}
    names: dict[str, str] = dict(_ACCOUNT_NAMES)

    for txn in _transactions:
        code = txn.get("accountCode", txn.get("account", "UNKNOWN"))
        amount = txn.get("amount", 0)
        # Debit increases debit-normal accounts; credit increases credit-normal.
        # For ledger balance purposes we store net signed balance:
        # debits add, credits subtract (cash perspective).
        if txn["type"] == "debit":
            balances[code] = balances.get(code, 0) + amount
        else:
            balances[code] = balances.get(code, 0) - amount

    # Apply journal entry legs.
    for je in _journal_entries:
        for leg in je.get("entries", []):
            code = leg.get("accountCode", "UNKNOWN")
            balances[code] = (
                balances.get(code, 0)
                + leg.get("debit", 0)
                - leg.get("credit", 0)
            )
            if code not in names and "accountName" in leg:
                names[code] = leg["accountName"]

    # Build account list; use absolute balance value for display.
    accounts = []
    for code in sorted(balances):
        accounts.append({
            "code": code,
            "name": names.get(code, f"Account {code}"),
            "balance": abs(balances[code]),
        })
    return accounts


def create_app() -> Flask:
    app = Flask(__name__)
    app.register_blueprint(make_health_blueprint("accounting-service"))

    @app.errorhandler(_BadParam)
    def _handle_bad_param(exc: _BadParam):
        return error("INVALID_QUERY_PARAM",
                     f"'{exc.name}' must be a positive integer")

    @app.post("/api/accounting/journal-entries")
    def create_journal_entry():
        data = request.get_json() or {}

        # Issue #5 — validate double-entry invariants before accepting.
        validation_error = _validate_journal_entry(data)
        if validation_error:
            return validation_error

        entry = {
            "id": f"je-{datetime.utcnow().timestamp()}",
            "date": data.get("date"),
            "description": data.get("description"),
            "entries": data.get("entries", []),
            "totalDebit": data.get("totalDebit", 0),
            "totalCredit": data.get("totalCredit", 0),
            "status": "posted",
            "createdAt": datetime.utcnow().isoformat() + "Z",
        }
        _journal_entries.append(entry)
        return success(entry, 201)

    @app.get("/api/accounting/transactions")
    def get_all_transactions():
        # Issues #3 & #4 — safe pagination param parsing.
        page = _parse_int(request.args.get("page"), 1, "page")
        limit = _parse_int(request.args.get("limit"), 10, "limit")
        err = _validate_pagination(page, limit)
        if err:
            return err
        return success(_paginate(_transactions, page, limit))

    @app.get("/api/accounting/transactions/<transaction_id>")
    def get_transaction_by_id(transaction_id):
        txn = next((t for t in _transactions if t["id"] == transaction_id), None)
        if not txn:
            return error("TRANSACTION_NOT_FOUND",
                         f"Transaction {transaction_id} not found", status_code=404)
        return success(txn)

    @app.get("/api/accounting/general-ledger")
    def get_general_ledger():
        # Issues #3 & #4 — safe pagination param parsing.
        page = _parse_int(request.args.get("page"), 1, "page")
        limit = _parse_int(request.args.get("limit"), 10, "limit")
        err = _validate_pagination(page, limit)
        if err:
            return err
        # Issue #2 — build ledger dynamically from transactions + journal entries.
        accounts = _build_ledger()
        return success(_paginate(accounts, page, limit))

    @app.get("/api/accounting/trial-balance")
    def get_trial_balance():
        # Issue #1 — compute totals from real data instead of returning literals.
        total_debits = sum(
            t["amount"] for t in _transactions if t["type"] == "debit"
        )
        total_credits = sum(
            t["amount"] for t in _transactions if t["type"] == "credit"
        )
        for je in _journal_entries:
            for leg in je.get("entries", []):
                total_debits += leg.get("debit", 0)
                total_credits += leg.get("credit", 0)

        return success({
            "date": datetime.utcnow().isoformat() + "Z",
            "totalDebits": total_debits,
            "totalCredits": total_credits,
            "balanced": total_debits == total_credits,
        })

    @app.errorhandler(404)
    def not_found(_):
        return error("NOT_FOUND", "Endpoint not found", status_code=404)

    return app


def _validate_pagination(page: int, limit: int):
    """Return a 400 error response if page/limit are out of range, else None."""
    if page < 1:
        return error("INVALID_PAGINATION", "page must be >= 1")
    if limit < 1:
        return error("INVALID_PAGINATION", "limit must be >= 1")
    if limit > 100:
        return error("INVALID_PAGINATION", "limit must be <= 100")
    return None


def _paginate(items, page, limit):
    total = len(items)
    total_pages = max(1, (total + limit - 1) // limit)
    start = (page - 1) * limit
    return {
        "items": items[start:start + limit],
        "pagination": {
            "page": page, "limit": limit,
            "totalPages": total_pages, "totalItems": total,
            "hasNextPage": page < total_pages,
            "hasPreviousPage": page > 1,
        },
    }


if __name__ == "__main__":
    app = create_app()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3013)), debug=False)
