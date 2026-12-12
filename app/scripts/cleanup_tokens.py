"""Delete expired refresh, verification and reset tokens, and mark pending
trip invitations past their expiry as ``expired`` (invitations are never
deleted: they are part of the trip's membership history; their senders are
notified). Notifications past their retention period are deleted too.

Expired rows are already useless (every lookup checks expiry); this keeps the
tables small. Schedule it daily, e.g. ``python -m app.scripts.cleanup_tokens``.
Tokens are kept for a grace period after expiry so recent sessions remain
auditable.
"""

import logging

from app.services.maintenance import clean_up


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    clean_up()


if __name__ == "__main__":
    main()
