"""Integer-only money helpers. Amounts are always integer minor units."""

CURRENCY_SYMBOLS = {"INR": "₹"}
MINOR_DIGITS = {"INR": 2}


def _group_indian(digits: str) -> str:
    """12345678 -> 1,23,45,678 (lakh/crore grouping)."""
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


def format_minor(amount_minor: int, currency: str = "INR") -> str:
    """Format integer minor units for messages, e.g. 100050 -> '₹1,000.50'."""
    digits = MINOR_DIGITS.get(currency, 2)
    sign = "-" if amount_minor < 0 else ""
    whole, fraction = divmod(abs(int(amount_minor)), 10**digits)
    grouped = _group_indian(str(whole)) if currency == "INR" else f"{whole:,}"
    symbol = CURRENCY_SYMBOLS.get(currency, f"{currency} ")
    return f"{sign}{symbol}{grouped}.{fraction:0{digits}d}" if digits else f"{sign}{symbol}{grouped}"
