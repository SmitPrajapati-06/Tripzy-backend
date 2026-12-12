"""CSV exports of a report.

UTF-8 with a byte-order mark (so Excel shows names correctly), CRLF line ends,
ISO dates, and plain amounts ("1250.50") with the currency in its own column.
One header row, then data: nothing that breaks an import.
"""

import csv
import io
import re
import unicodedata
from collections.abc import Callable, Iterable

from app.core.money import MINOR_DIGITS
from app.services.report_service import Report

Table = tuple[list[str], Iterable[list[str]]]

# A spreadsheet treats a cell starting with one of these as a formula.
_FORMULA = tuple("=+-@\t\r\n＝＋－＠")


def safe_text(value: str | None) -> str:
    """Text people typed, made harmless for spreadsheets (CSV injection)."""
    text = value or ""
    return f"'{text}" if text.startswith(_FORMULA) or text.lstrip().startswith(_FORMULA) else text


def plain_amount(minor: int | None, currency: str) -> str:
    """125050 -> "1250.50". Integers only."""
    if minor is None:
        return ""
    digits = MINOR_DIGITS.get(currency, 2)
    whole, fraction = divmod(abs(minor), 10**digits)
    return f"{'-' if minor < 0 else ''}{whole}" + (f".{fraction:0{digits}d}" if digits else "")


def plain_percent(bp: int | None) -> str:
    return "" if bp is None else f"{bp // 100}.{bp % 100:02d}"


def file_name(report: Report, kind: str, extension: str) -> str:
    """Tripzy_Trip_Report_Goa_2026-12-10.pdf: plain ASCII, safe on every system."""
    ascii_name = unicodedata.normalize("NFKD", report.trip.name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "_", ascii_name).strip("_")[:40].strip("_") or "Trip"
    day = report.generated_at.astimezone(report.query.zone).date().isoformat()
    return f"Tripzy_{kind}_{slug}_{day}.{extension}"


def _expenses(r: Report) -> Table:
    """One row per expense."""
    cur = r.trip.currency

    def people(pairs: list[tuple[str, int | None]]) -> str:
        return safe_text("; ".join(f"{name} ({plain_amount(a, cur) or 'not calculated'})" for name, a in pairs))

    return [
        "Expense ID", "Date", "Title", "Category", "Amount", "Currency", "Payers (amount paid)", "Participants (share)",
        "Payer count", "Participant count", "Created by",
    ], (
        [
            str(e.id), e.expense_date.isoformat(), safe_text(e.title), safe_text(e.category.name),
            plain_amount(e.amount_minor, cur), cur,
            people([(p.user.full_name, p.amount_minor) for p in e.payers]),
            people([(p.user.full_name, p.share_minor) for p in e.participants]),
            str(len(e.payers)), str(len(e.participants)), safe_text(e.created_by.full_name),
        ]
        for e in r.every_expense()
    )


def _transactions(r: Report) -> Table:
    """One row per person per role. An expense's "Paid" rows add up to its
    amount, and so do its "Share" rows."""
    cur = r.trip.currency

    def rows() -> Iterable[list[str]]:
        for e in r.every_expense():
            entries = [("Paid", p.user, p.amount_minor) for p in e.payers]
            entries += [("Share", p.user, p.share_minor) for p in e.participants]
            for kind, user, amount in entries:
                yield [
                    str(e.id), e.expense_date.isoformat(), safe_text(e.title), safe_text(e.category.name),
                    plain_amount(e.amount_minor, cur), cur, kind, safe_text(user.full_name), plain_amount(amount, cur),
                    safe_text(e.created_by.full_name),
                ]

    return [
        "Expense ID", "Date", "Title", "Category", "Expense amount", "Currency", "Entry type", "Person", "Person amount", "Created by",
    ], rows()


def _categories(r: Report) -> Table:
    cur = r.trip.currency
    return ["Category", "Total", "Currency", "Expenses", "Percent of spending"], (
        [safe_text(c.category.name), plain_amount(c.total_minor, cur), cur, str(c.expense_count), plain_percent(c.percent_bp)]
        for c in r.categories
    )


BALANCE_STATUS = {"gets_back": "Gets back", "owes": "Owes", "settled": "Settled"}


def _members(r: Report) -> Table:
    cur = r.trip.currency
    return [
        "Member", "Role", "Currency", "Paid", "Percent of paid", "Share of expenses", "Percent of shares", "Net (paid - share)",
        "Expenses paid for", "Expenses taken part in", "Payments made (confirmed, whole trip)",
        "Payments received (confirmed, whole trip)", "Current balance (whole trip)", "Balance status",
    ], (
        [
            safe_text(m.user.full_name), (m.role or "").capitalize() if m.is_active_member else "Left the trip", cur,
            plain_amount(m.paid_minor, cur), plain_percent(m.paid_percent_bp), plain_amount(m.share_minor, cur),
            plain_percent(m.share_percent_bp), plain_amount(m.net_minor, cur), str(m.paid_count), str(m.participated_count),
            plain_amount(m.settlements_paid_minor, cur), plain_amount(m.settlements_received_minor, cur),
            plain_amount(m.outstanding_minor, cur), BALANCE_STATUS[m.status],
        ]
        for m in r.members
    )


BUDGET_STATUS = {
    "not_set": "No budget set", "zero": "Budget is zero", "under": "Within budget", "exact": "Budget fully used", "over": "Over budget",
}


def _budget(r: Report) -> Table:
    b, cur = r.budget, r.trip.currency
    return [
        "Trip", "Currency", "Estimated budget", "Actual spending (whole trip)", "Remaining", "Over budget by", "Used (%)", "Status",
        "Report from", "Report to", "Spending in this report",
    ], [
        [
            safe_text(r.trip.name), cur, plain_amount(b.budget_minor, cur), plain_amount(b.actual_minor, cur),
            plain_amount(b.remaining_minor, cur), plain_amount(b.over_minor, cur) if b.budget_minor is not None else "",
            plain_percent(b.utilization_bp), BUDGET_STATUS[b.status],
            r.period.date_from.isoformat() if r.period.date_from else "", r.period.date_to.isoformat() if r.period.date_to else "",
            plain_amount(b.selected_minor, cur),
        ]
    ]


REPORTS: dict[str, tuple[str, Callable[[Report], Table]]] = {
    "expenses": ("Trip_Report", _expenses),
    "transactions": ("Transactions", _transactions),
    "categories": ("Categories", _categories),
    "members": ("Members", _members),
    "budget": ("Budget", _budget),
}


def render_csv(report: Report, kind: str) -> tuple[str, bytes]:
    """(file name, content)"""
    label, build = REPORTS[kind]
    header, rows = build(report)
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return file_name(report, label, "csv"), out.getvalue().encode("utf-8-sig")
