"""Send notification emails that are due, including retries of failed ones.

The app already sends them right after the request that caused them; this
catches up after the mail server was down or the app restarted. Schedule it
every few minutes: ``python -m app.scripts.deliver_notification_emails``.
Safe to run at the same time as the app or another copy of itself.
"""

import logging

from app.services.email_outbox import deliver_due


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.info("Sent %d notification emails", deliver_due(limit=200))


if __name__ == "__main__":
    main()
