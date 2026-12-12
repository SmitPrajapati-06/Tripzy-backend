"""Check every trip's balances and, on request, repair expense splits.

    python -m app.scripts.reconcile_balances                  # report only (dry run)
    python -m app.scripts.reconcile_balances --trip <id>      # one trip
    python -m app.scripts.reconcile_balances --apply          # recalculate broken splits

The report lists every integrity issue the Settlements tab shows (missing,
stale or out-of-sync splits, wrong totals, another engine version) plus trips
whose balances don't add up to zero.

``--apply`` only **recalculates splits from each expense's saved
configuration** (reason ``recalculated``, a new revision, one transaction per
expense), exactly like the "Recalculate" button. It never edits a settlement,
an expense amount or a balance directly. Expenses whose configuration no
longer validates are reported and left for a person to fix.
"""

import argparse
import sys
import uuid

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.session import SessionLocal
from app.models import Expense, SplitReason, Trip
from app.services.settlement_service import BalanceCalculator
from app.services.split_service import SplitStore, split_input
from app.services.splitting import SplitError, calculate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="recalculate broken splits (default: report only)")
    parser.add_argument("--trip", type=uuid.UUID, help="only this trip")
    args = parser.parse_args(argv)

    problems = repaired = skipped = 0
    with SessionLocal() as db:
        stmt = select(Trip.id, Trip.name, Trip.currency).where(Trip.deleted_at.is_(None)).order_by(Trip.created_at)
        if args.trip:
            stmt = stmt.where(Trip.id == args.trip)
        trips = db.execute(stmt).all()
        calculator = BalanceCalculator(db)
        for trip_id, name, currency in trips:
            report = calculator.integrity(trip_id, currency)
            ledger = calculator.ledger(trip_id)
            if report.ok and not ledger.problem:
                continue
            problems += 1
            print(f"Trip {trip_id} ({name}):")
            if ledger.problem:
                print(f"  balances: {ledger.problem}")
            broken: set[uuid.UUID] = set()
            for issue in report.issues:
                print(f"  {issue.code}: {issue.expense_title} ({issue.expense_id}) - {issue.message}")
                if issue.expense_id and issue.code != "currency_mismatch":
                    broken.add(issue.expense_id)
            if not args.apply:
                continue
            for expense_id in sorted(broken, key=str):
                expense = db.scalar(
                    select(Expense)
                    .where(Expense.id == expense_id)
                    .options(selectinload(Expense.payers), selectinload(Expense.participants))
                )
                try:
                    result = calculate(split_input(expense))
                except SplitError as exc:
                    skipped += 1
                    print(f"  skip {expense_id}: {exc.message}")
                    continue
                SplitStore(db).save(expense, result, SplitReason.RECALCULATED, None)
                db.commit()
                repaired += 1
    print(f"Trips checked: {len(trips)}. Trips with problems: {problems}.")
    if args.apply:
        print(f"Splits recalculated: {repaired}. Skipped (invalid configuration): {skipped}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
