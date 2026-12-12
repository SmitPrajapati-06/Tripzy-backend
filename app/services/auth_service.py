"""Authentication business logic.

Session model
-------------
* **Access token** – short-lived JWT (default 15 min) returned in the response
  body. The SPA keeps it in memory only (never localStorage).
* **Refresh token** – 256-bit opaque random value in an ``HttpOnly`` cookie
  scoped to ``/api/v1/auth``. Only its SHA-256 hash is stored. Every refresh
  *rotates* it; presenting an already-rotated token outside a short grace
  window is treated as theft and revokes the whole session family.
* **Remember me** – off: the cookie is a browser-session cookie and the server
  session expires after ``SESSION_REFRESH_TTL_HOURS`` of inactivity. On: a
  persistent cookie and a ``REMEMBER_ME_REFRESH_TTL_DAYS`` sliding expiry.
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode

from fastapi import status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import rate_limit
from app.core.config import get_settings
from app.core.exceptions import AppError, Conflict, NotAuthenticated
from app.core.security import (
    burn_password_check,
    create_access_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    password_needs_rehash,
    verify_password,
)
from app.db.types import utcnow
from app.models import ActivityAction, EmailVerificationToken, NotificationType, PasswordResetToken, RefreshToken, User
from app.repositories.token_repository import (
    EmailVerificationTokenRepository,
    PasswordResetTokenRepository,
    RefreshTokenRepository,
)
from app.repositories.user_repository import UserRepository, normalize_email
from app.services import email_service
from app.services.activity_service import ActivityService
from app.services.notification_events import Notifier
from app.services.email_service import OutgoingEmail

logger = logging.getLogger("tripzy.auth")

EmailScheduler = Callable[[OutgoingEmail], None]

GENERIC_FORGOT_MESSAGE = (
    "If an account exists for that email, we've sent a link to reset the password."
)
GENERIC_RESEND_MESSAGE = (
    "If that email belongs to an account awaiting verification, we've sent a new link."
)


@dataclass
class ClientInfo:
    ip: str | None = None
    user_agent: str | None = None


@dataclass
class IssuedSession:
    user: User
    access_token: str
    expires_in: int
    refresh_token: str
    remember_me: bool
    refresh_max_age: int  # seconds, used for the cookie when remember_me is on


class InvalidCredentials(AppError):
    status_code = status.HTTP_401_UNAUTHORIZED
    code = "invalid_credentials"
    message = "Incorrect email or password."


def _frontend_link(path: str, token: str) -> str:
    return f"{get_settings().frontend_url}{path}?{urlencode({'token': token})}"


class AuthService:
    def __init__(self, db: Session, schedule_email: EmailScheduler | None = None) -> None:
        self.db = db
        self.settings = get_settings()
        self.users = UserRepository(db)
        self.refresh_tokens = RefreshTokenRepository(db)
        self.verification_tokens = EmailVerificationTokenRepository(db)
        self.reset_tokens = PasswordResetTokenRepository(db)
        self._schedule_email = schedule_email or email_service.send_email

    # --- Sessions --------------------------------------------------------

    def _refresh_ttl(self, remember_me: bool) -> timedelta:
        if remember_me:
            return timedelta(days=self.settings.remember_me_refresh_ttl_days)
        return timedelta(hours=self.settings.session_refresh_ttl_hours)

    def issue_session(
        self,
        user: User,
        *,
        remember_me: bool,
        client: ClientInfo,
        family_id: uuid.UUID | None = None,
    ) -> tuple[IssuedSession, RefreshToken]:
        raw_refresh = generate_opaque_token()
        ttl = self._refresh_ttl(remember_me)
        record = self.refresh_tokens.add(
            RefreshToken(
                user_id=user.id,
                family_id=family_id or uuid.uuid4(),
                token_hash=hash_token(raw_refresh),
                remember_me=remember_me,
                expires_at=utcnow() + ttl,
                user_agent=(client.user_agent or "")[:255] or None,
                ip_address=(client.ip or "")[:45] or None,
            )
        )
        access, expires_in = create_access_token(
            user_id=user.id, token_version=user.token_version, session_id=record.family_id
        )
        session = IssuedSession(
            user=user,
            access_token=access,
            expires_in=expires_in,
            refresh_token=raw_refresh,
            remember_me=remember_me,
            refresh_max_age=int(ttl.total_seconds()),
        )
        return session, record

    # --- Registration & verification -------------------------------------

    def register(self, *, full_name: str, email: str, password: str) -> User:
        email = normalize_email(email)
        if self.users.email_exists(email):
            raise Conflict("An account with this email already exists.", code="email_taken")
        user = User(full_name=full_name, email=email, password_hash=hash_password(password))
        try:
            self.users.add(user)
        except IntegrityError as exc:  # concurrent registration with the same email
            self.db.rollback()
            raise Conflict("An account with this email already exists.", code="email_taken") from exc
        ActivityService(self.db).account(user, ActivityAction.ACCOUNT_CREATED, key=f"account_created:{user.id}")
        self.send_verification(user)
        self.db.commit()
        return user

    def send_verification(self, user: User, *, new_email: str | None = None) -> None:
        self.verification_tokens.invalidate_outstanding(user.id, email_change=new_email is not None)
        raw = generate_opaque_token()
        hours = self.settings.email_verification_token_expire_hours
        self.verification_tokens.add(
            EmailVerificationToken(
                user_id=user.id,
                token_hash=hash_token(raw),
                new_email=new_email,
                expires_at=utcnow() + timedelta(hours=hours),
            )
        )
        self._schedule_email(
            email_service.verification_email(
                new_email or user.email,
                user.full_name,
                _frontend_link("/verify-email", raw),
                hours,
                email_change=new_email is not None,
            )
        )

    def resend_verification(self, email: str) -> str:
        email = normalize_email(email)
        # Applied whether or not the account exists, so it reveals nothing.
        rate_limit.enforce(f"resend:email:{email}", limit=3, window_seconds=900)
        user = self.users.get_by_email(email)
        if user and user.is_active and not user.is_email_verified:
            self.send_verification(user)
            self.db.commit()
        return GENERIC_RESEND_MESSAGE

    def verify_email(self, raw_token: str) -> tuple[User, bool]:
        """Return ``(user, email_changed)``."""
        token = self.verification_tokens.get_by_hash(hash_token(raw_token))
        if token is None:
            raise AppError("This verification link is invalid.", code="invalid_token")
        if token.used_at is not None:
            raise AppError(
                "This verification link has already been used. If your email is verified, just sign in.",
                code="token_used",
            )
        if token.expires_at <= utcnow():
            raise AppError("This verification link has expired. Request a new one.", code="token_expired")

        user = self.users.get(token.user_id)
        if user is None or not user.is_active:
            raise AppError("This verification link is invalid.", code="invalid_token")

        now = utcnow()
        token.used_at = now
        email_changed = False
        if token.new_email:
            if self.users.email_exists(token.new_email):
                self.db.commit()  # keep the token consumed
                raise Conflict("That email address is already in use by another account.", code="email_taken")
            old_email = user.email
            user.email = token.new_email
            email_changed = True
            self._schedule_email(email_service.email_change_notice(old_email, user.full_name, user.email))
        if email_changed or not user.is_email_verified:
            user.email_verified_at = now
        user.is_email_verified = True
        if email_changed:
            ActivityService(self.db).account(user, ActivityAction.ACCOUNT_EMAIL_CHANGED)
        else:
            self._log_verified(user)
        notifier = Notifier(self.db)
        if email_changed:
            notifier.account(
                user, NotificationType.EMAIL_CHANGED, "Your email address was changed",
                "You now sign in with your new address. If this wasn't you, reset your password right away.",
            )
        notifier.account_verified(user)
        try:
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise Conflict("That email address is already in use by another account.", code="email_taken") from exc
        return user, email_changed

    def _log_verified(self, user: User) -> None:
        ActivityService(self.db).account(
            user, ActivityAction.ACCOUNT_EMAIL_VERIFIED, key=f"account_email_verified:{user.id}"
        )

    # --- Login / refresh / logout ----------------------------------------

    def login(self, *, email: str, password: str, remember_me: bool, client: ClientInfo) -> IssuedSession:
        email = normalize_email(email)
        rate_limit.enforce(f"login:email:{email}", limit=10, window_seconds=900)
        user = self.users.get_by_email(email)
        if user is None:
            burn_password_check(password)
            raise InvalidCredentials()
        if not verify_password(password, user.password_hash):
            raise InvalidCredentials()
        # Status is only disclosed after the correct password was supplied.
        if not user.is_active:
            raise AppError(
                "This account is not active. Contact support for help.",
                code="account_inactive",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if not user.is_email_verified:
            raise AppError(
                "Please verify your email before signing in. Check your inbox or request a new link.",
                code="email_not_verified",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if password_needs_rehash(user.password_hash):
            user.password_hash = hash_password(password)
        user.last_login_at = utcnow()
        session, _ = self.issue_session(user, remember_me=remember_me, client=client)
        self.db.commit()
        return session

    def refresh(self, raw_token: str | None, client: ClientInfo) -> IssuedSession:
        if not raw_token:
            raise NotAuthenticated("Your session has ended. Please sign in again.", code="session_expired")
        token = self.refresh_tokens.get_by_hash(hash_token(raw_token), for_update=True)
        now = utcnow()
        if token is None:
            raise NotAuthenticated("Your session has ended. Please sign in again.", code="session_expired")

        if token.revoked_at is not None:
            grace = timedelta(seconds=self.settings.refresh_reuse_grace_seconds)
            if token.rotated_at is not None and now - token.rotated_at <= grace:
                # Benign race: another tab rotated this token a moment ago.
                raise NotAuthenticated("Session was just refreshed; retry.", code="refresh_conflict")
            if token.rotated_at is not None:
                logger.warning("Refresh-token reuse detected; revoking session family %s", token.family_id)
                self.refresh_tokens.revoke_family(token.family_id)
                if owner := self.users.get(token.user_id):
                    # One per session, however often the stolen token is tried.
                    ActivityService(self.db).account(
                        owner, ActivityAction.ACCOUNT_SESSION_REVOKED, system=True, key=f"session_revoked:{token.family_id}"
                    )
                self.db.commit()
            raise NotAuthenticated("Your session has ended. Please sign in again.", code="session_expired")

        if token.expires_at <= now:
            raise NotAuthenticated("Your session has expired. Please sign in again.", code="session_expired")

        user = self.users.get(token.user_id)
        if user is None or not user.is_active or not user.is_email_verified:
            self.refresh_tokens.revoke_family(token.family_id)
            self.db.commit()
            raise NotAuthenticated("Your session has ended. Please sign in again.", code="session_expired")

        session, new_record = self.issue_session(
            user, remember_me=token.remember_me, client=client, family_id=token.family_id
        )
        token.revoked_at = now
        token.rotated_at = now
        token.replaced_by_id = new_record.id
        self.db.commit()
        return session

    def logout(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        token = self.refresh_tokens.get_by_hash(hash_token(raw_token))
        if token is not None:
            self.refresh_tokens.revoke_family(token.family_id)
            self.db.commit()

    # --- Password recovery -----------------------------------------------

    def forgot_password(self, email: str, client: ClientInfo) -> str:
        email = normalize_email(email)
        rate_limit.enforce(f"forgot:email:{email}", limit=3, window_seconds=900)
        user = self.users.get_by_email(email)
        if user and user.is_active:
            self.reset_tokens.invalidate_outstanding(user.id)
            raw = generate_opaque_token()
            minutes = self.settings.password_reset_token_expire_minutes
            self.reset_tokens.add(
                PasswordResetToken(
                    user_id=user.id,
                    token_hash=hash_token(raw),
                    expires_at=utcnow() + timedelta(minutes=minutes),
                    requested_ip=(client.ip or "")[:45] or None,
                )
            )
            self._schedule_email(
                email_service.password_reset_email(
                    user.email, user.full_name, _frontend_link("/reset-password", raw), minutes
                )
            )
            self.db.commit()
        else:
            # Spend comparable time so response timing does not reveal registration.
            burn_password_check(email)
        return GENERIC_FORGOT_MESSAGE

    def reset_password(self, raw_token: str, new_password: str) -> None:
        token = self.reset_tokens.get_by_hash(hash_token(raw_token))
        if token is None or token.used_at is not None or token.expires_at <= utcnow():
            raise AppError(
                "This reset link is invalid or has expired. Request a new one.", code="invalid_or_expired_token"
            )
        user = self.users.get(token.user_id)
        if user is None or not user.is_active:
            raise AppError(
                "This reset link is invalid or has expired. Request a new one.", code="invalid_or_expired_token"
            )
        now = utcnow()
        token.used_at = now
        self.reset_tokens.invalidate_outstanding(user.id)
        self.set_password(user, new_password)
        # Clicking the emailed link proves ownership of the address.
        if not user.is_email_verified:
            user.is_email_verified = True
            user.email_verified_at = now
            self._log_verified(user)
        self.refresh_tokens.revoke_all_for_user(user.id)
        ActivityService(self.db).account(user, ActivityAction.ACCOUNT_PASSWORD_RESET)
        Notifier(self.db).account(
            user, NotificationType.PASSWORD_CHANGED, "Your password was reset",
            "Every device was signed out. If this wasn't you, reset your password right away.",
        )
        self.db.commit()

    @staticmethod
    def set_password(user: User, new_password: str) -> None:
        user.password_hash = hash_password(new_password)
        user.password_changed_at = utcnow()
        user.token_version += 1  # invalidates every outstanding access token

    # --- Lookups used by dependencies ------------------------------------

    def session_is_active(self, family_id: uuid.UUID) -> bool:
        return (
            self.db.scalar(
                select(RefreshToken.id)
                .where(
                    RefreshToken.family_id == family_id,
                    RefreshToken.revoked_at.is_(None),
                    RefreshToken.expires_at > utcnow(),
                )
                .limit(1)
            )
            is not None
        )

    def session_remember_me(self, family_id: uuid.UUID) -> bool:
        return bool(
            self.db.scalar(
                select(RefreshToken.remember_me)
                .where(RefreshToken.family_id == family_id)
                .order_by(RefreshToken.created_at.desc())
                .limit(1)
            )
        )
