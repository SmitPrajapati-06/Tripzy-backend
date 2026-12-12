"""Calculate splits for expenses saved before Phase 5 (idempotent).

    python -m app.scripts.backfill_splits            # report only (dry run)
    python -m app.scripts.backfill_splits --apply    # calculate and save

Only expenses with no calculation at all are touched; each gets revision 1
with reason ``backfill``, in its own transaction. Expenses whose stored
configuration no longer validates are reported and skipped, never guessed.
"""

import argparse
import sys

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.session import SessionLocal
from app.models import Expense, ExpenseSplitCalculation, SplitReason
from app.services.split_service import SplitStore, split_input
from app.services.splitting import SplitError, calculate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="save the calculations (default: report only)")
    args = parser.parse_args(argv)

    done = skipped = 0
    with SessionLocal() as db:
        calculated = select(ExpenseSplitCalculation.expense_id).distinct()
        ids = list(db.scalars(select(Expense.id).where(Expense.id.not_in(calculated)).order_by(Expense.created_at)))
        print(f"Expenses without a calculated split: {len(ids)}")
        for expense_id in ids:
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
            if args.apply:
                SplitStore(db).save(expense, result, SplitReason.BACKFILL, None)
                db.commit()
            done += 1
    verb = "Calculated" if args.apply else "Would calculate"
    print(f"{verb}: {done}. Skipped (invalid configuration): {skipped}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
