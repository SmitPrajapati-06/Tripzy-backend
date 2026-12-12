"""Predefined expense categories (Phase 4).

Categories are rows in ``expense_categories`` (seeded by migration 0004 and,
for the SQLite test database, when the table is created). The ``icon`` is only
an identifier; the frontend maps it to a component from its own icon library
(src/utils/expenses.js), so no markup or code is ever stored in the database.

Keys are stable: never rename or reuse one. To retire a category set
``is_active`` to false; existing expenses keep pointing at it.
"""

from typing import NamedTuple


class CategoryDef(NamedTuple):
    id: str
    name: str
    icon: str
    sort_order: int


EXPENSE_CATEGORIES: tuple[CategoryDef, ...] = (
    CategoryDef("food_dining", "Food & Dining", "utensils", 10),
    CategoryDef("accommodation", "Accommodation", "bed-double", 20),
    CategoryDef("transportation", "Transportation", "bus", 30),
    CategoryDef("flights_tickets", "Flights & Tickets", "plane", 40),
    CategoryDef("shopping", "Shopping", "shopping-bag", 50),
    CategoryDef("groceries", "Groceries", "shopping-cart", 60),
    CategoryDef("entertainment", "Entertainment", "clapperboard", 70),
    CategoryDef("activities", "Activities & Adventure", "mountain", 80),
    CategoryDef("fuel", "Fuel", "fuel", 90),
    CategoryDef("medical", "Medical & Emergency", "heart-pulse", 100),
    CategoryDef("utilities", "Utilities", "plug-zap", 110),
    CategoryDef("other", "Other", "receipt-text", 120),
)
