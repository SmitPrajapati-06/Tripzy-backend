"""Housekeeping that has to run on a schedule: the scripts and the cron endpoint share it."""

import logging
import time
from datetime import timedelta

from sqlalchemy import delete

from app.db.session import SessionLocal
from app.db.types import utcnow
from app.models import RateLimitCounter
from app.repositories.token_repository import (
    EmailVerificationTokenRepository,
    PasswordResetTokenRepository,
    RefreshTokenRepository,
)
from app.services.membership_service import expire_invitations
from app.services.notification_service import NotificationService

logger = logging.getLogger("tripzy.maintenance")
RETENTION = timedelta(days=7)


def clean_up() -> dict[str, int]:
    """Safe to run at any time, twice, or at the same time as another copy."""
    cutoff = utcnow() - RETENTION
    with SessionLocal() as db:
        counts = {
            "refresh_tokens": RefreshTokenRepository(db).delete_expired(cutoff),
            "email_verification_tokens": EmailVerificationTokenRepository(db).delete_expired(cutoff),
            "password_reset_tokens": PasswordResetTokenRepository(db).delete_expired(cutoff),
        }
        expired_invitations = expire_invitations(db)
        counts["notifications"] = NotificationService(db).delete_expired()
        counts["rate_limits"] = db.execute(delete(RateLimitCounter).where(RateLimitCounter.expires_at < int(time.time()))).rowcount
        db.commit()
    for table, count in counts.items():
        logger.info("Deleted %d expired rows from %s", count, table)
    logger.info("Marked %d trip invitations as expired", expired_invitations)
    return counts | {"expired_invitations": expired_invitations}
