"""Profile management for the authenticated user."""

import uuid

from sqlalchemy.orm import Session

from app.core import rate_limit
from app.core.exceptions import AppError, Conflict
from app.core.security import verify_password
from app.models import ActivityAction, NotificationType, User
from app.repositories.user_repository import UserRepository, normalize_email
from app.schemas.user import UserUpdate
from app.services.activity_service import ActivityService
from app.services.auth_service import AuthService, ClientInfo, EmailScheduler, IssuedSession
from app.services.notification_events import Notifier


class InvalidCurrentPassword(AppError):
    code = "invalid_current_password"
    message = "Your current password is incorrect."


class UserService:
    def __init__(self, db: Session, schedule_email: EmailScheduler | None = None) -> None:
        self.db = db
        self.users = UserRepository(db)
        self.auth = AuthService(db, schedule_email)

    def update_profile(self, user: User, data: UserUpdate) -> User:
        old_name, old_avatar = user.full_name, user.avatar_id
        if "full_name" in data.model_fields_set and data.full_name is not None:
            user.full_name = data.full_name
        if "avatar_id" in data.model_fields_set:
            user.avatar_id = data.avatar_id  # None clears the avatar
        history = ActivityService(self.db)
        if user.full_name != old_name:
            history.account(
                user, ActivityAction.ACCOUNT_PROFILE_UPDATED, old={"full_name": old_name}, new={"full_name": user.full_name}
            )
        if user.avatar_id != old_avatar:
            history.account(
                user, ActivityAction.ACCOUNT_AVATAR_CHANGED, old={"avatar_id": old_avatar}, new={"avatar_id": user.avatar_id}
            )
        self.db.commit()
        self.db.refresh(user)
        return user

    def _check_current_password(self, user: User, password: str) -> None:
        rate_limit.enforce(f"reauth:user:{user.id}", limit=5, window_seconds=900)
        if not verify_password(password, user.password_hash):
            raise InvalidCurrentPassword()

    def change_password(
        self,
        user: User,
        *,
        current_password: str,
        new_password: str,
        session_id: uuid.UUID,
        client: ClientInfo,
    ) -> IssuedSession:
        """Change the password, sign out every other device and return a fresh
        session for the current device (its old tokens are invalidated too)."""
        self._check_current_password(user, current_password)
        remember_me = self.auth.session_remember_me(session_id)
        AuthService.set_password(user, new_password)
        self.auth.refresh_tokens.revoke_all_for_user(user.id)
        session, _ = self.auth.issue_session(user, remember_me=remember_me, client=client)
        ActivityService(self.db).account(user, ActivityAction.ACCOUNT_PASSWORD_CHANGED)
        Notifier(self.db).account(
            user, NotificationType.PASSWORD_CHANGED, "Your password was changed",
            "Your other devices were signed out. If this wasn't you, reset your password right away.",
        )
        self.db.commit()
        return session

    def request_email_change(self, user: User, *, new_email: str, current_password: str) -> str:
        self._check_current_password(user, current_password)
        new_email = normalize_email(new_email)
        if new_email == user.email:
            raise AppError("That is already your email address.", code="same_email")
        if self.users.email_exists(new_email):
            raise Conflict("That email address is already in use by another account.", code="email_taken")
        self.auth.send_verification(user, new_email=new_email)
        self.db.commit()
        return new_email
