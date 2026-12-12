import uuid
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.db.types import utcnow
from app.models import EmailVerificationToken, PasswordResetToken, RefreshToken


class RefreshTokenRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def add(self, token: RefreshToken) -> RefreshToken:
        self.db.add(token)
        self.db.flush()
        return token

    def get_by_hash(self, token_hash: str, *, for_update: bool = False) -> RefreshToken | None:
        stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        if for_update:
            stmt = stmt.with_for_update()  # serialises concurrent rotations (PostgreSQL)
        return self.db.scalar(stmt)

    def revoke_family(self, family_id: uuid.UUID) -> None:
        self.db.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )

    def revoke_all_for_user(self, user_id: uuid.UUID, *, except_family: uuid.UUID | None = None) -> None:
        stmt = update(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
        )
        if except_family is not None:
            stmt = stmt.where(RefreshToken.family_id != except_family)
        self.db.execute(stmt.values(revoked_at=utcnow()))

    def delete_expired(self, before: datetime) -> int:
        result = self.db.execute(delete(RefreshToken).where(RefreshToken.expires_at < before))
        return result.rowcount or 0


class EmailVerificationTokenRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def add(self, token: EmailVerificationToken) -> EmailVerificationToken:
        self.db.add(token)
        self.db.flush()
        return token

    def get_by_hash(self, token_hash: str) -> EmailVerificationToken | None:
        return self.db.scalar(
            select(EmailVerificationToken).where(EmailVerificationToken.token_hash == token_hash)
        )

    def invalidate_outstanding(self, user_id: uuid.UUID, *, email_change: bool) -> None:
        """Mark unused tokens of the same kind as used so only the newest link works."""
        kind = (
            EmailVerificationToken.new_email.is_not(None)
            if email_change
            else EmailVerificationToken.new_email.is_(None)
        )
        self.db.execute(
            update(EmailVerificationToken)
            .where(
                EmailVerificationToken.user_id == user_id,
                EmailVerificationToken.used_at.is_(None),
                kind,
            )
            .values(used_at=utcnow())
        )

    def delete_expired(self, before: datetime) -> int:
        result = self.db.execute(
            delete(EmailVerificationToken).where(EmailVerificationToken.expires_at < before)
        )
        return result.rowcount or 0


class PasswordResetTokenRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def add(self, token: PasswordResetToken) -> PasswordResetToken:
        self.db.add(token)
        self.db.flush()
        return token

    def get_by_hash(self, token_hash: str) -> PasswordResetToken | None:
        return self.db.scalar(select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash))

    def invalidate_outstanding(self, user_id: uuid.UUID) -> None:
        self.db.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
            .values(used_at=utcnow())
        )

    def delete_expired(self, before: datetime) -> int:
        result = self.db.execute(delete(PasswordResetToken).where(PasswordResetToken.expires_at < before))
        return result.rowcount or 0
