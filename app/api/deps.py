import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import BackgroundTasks, Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.exceptions import AppError, NotAuthenticated, PermissionDenied
from app.core.rate_limit import client_ip, enforce
from app.core.security import InvalidAccessToken, decode_access_token
from app.db.session import get_db
from app.models import User
from app.services import email_outbox, email_service
from app.services.auth_service import AuthService, ClientInfo, EmailScheduler

DbSession = Annotated[Session, Depends(get_db)]

_bearer = HTTPBearer(auto_error=False, description="JWT access token from /auth/login or /auth/refresh")

CLIENT_HEADER = "X-Tripzy-Client"


def get_client_info(request: Request) -> ClientInfo:
    return ClientInfo(ip=client_ip(request), user_agent=request.headers.get("user-agent"))


def get_email_scheduler(background_tasks: BackgroundTasks) -> EmailScheduler:
    """Emails are sent after the response is returned."""

    def schedule(mail: email_service.OutgoingEmail) -> None:
        background_tasks.add_task(email_service.send_email, mail)

    return schedule


def require_client_header(
    x_tripzy_client: Annotated[str | None, Header(alias=CLIENT_HEADER, include_in_schema=False)] = None,
) -> None:
    """CSRF defence for cookie-authenticated endpoints (refresh, logout).

    Browsers cannot attach a custom header to a cross-site request without a
    CORS preflight, which our CORS policy only allows for trusted origins.
    Combined with ``SameSite`` cookies this blocks cross-site request forgery.
    """
    if not x_tripzy_client:
        raise AppError("Missing client header.", code="csrf_check_failed", status_code=403)


def deliver_queued_emails(db: DbSession, background_tasks: BackgroundTasks) -> None:
    """Send the notification emails this request queued, after its response.

    Added to every router whose writes can notify people. Does nothing for
    requests that queued none."""
    background_tasks.add_task(_deliver_queued, db)


def _deliver_queued(db: Session) -> None:
    ids = email_outbox.take_queued(db)
    if ids:
        db.close()  # don't hold a database connection while talking to the mail server
        email_outbox.deliver_due()


@dataclass
class AuthContext:
    user: User
    session_id: uuid.UUID
    expires_at: float  # unix time the access token expires


def get_auth_context(
    db: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AuthContext:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise NotAuthenticated()
    return authenticate_token(db, credentials.credentials)


def authenticate_token(db: Session, token: str) -> AuthContext:
    """Every check an access token must pass (HTTP requests and WebSockets)."""
    try:
        payload = decode_access_token(token)
        user_id = uuid.UUID(payload["sub"])
        session_id = uuid.UUID(payload["sid"])
    except InvalidAccessToken as exc:
        message = "Your session has expired." if exc.code == "token_expired" else "Invalid access token."
        raise NotAuthenticated(message, code=exc.code) from exc
    except (ValueError, KeyError) as exc:
        raise NotAuthenticated("Invalid access token.", code="invalid_token") from exc

    user = db.get(User, user_id)
    if user is None or payload["ver"] != user.token_version:
        raise NotAuthenticated("Invalid access token.", code="invalid_token")
    # Logout revokes the session family; reject its access tokens immediately.
    if not AuthService(db).session_is_active(session_id):
        raise NotAuthenticated("Your session has ended. Please sign in again.", code="session_expired")
    if not user.is_active:
        raise PermissionDenied("This account is not active.", code="account_inactive")
    if not user.is_email_verified:
        raise PermissionDenied("Please verify your email address first.", code="email_not_verified")
    return AuthContext(user=user, session_id=session_id, expires_at=float(payload["exp"]))


CurrentAuth = Annotated[AuthContext, Depends(get_auth_context)]


def get_current_user(auth: CurrentAuth) -> User:
    return auth.user


CurrentUser = Annotated[User, Depends(get_current_user)]


def get_optional_user(
    db: DbSession,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User | None:
    """For public endpoints that show more to signed-in users. No credentials
    means anonymous; *invalid* credentials still get a 401 so the client can
    refresh its session and retry instead of silently being treated as a guest."""
    if credentials is None:
        return None
    return get_auth_context(db, credentials).user


OptionalUser = Annotated[User | None, Depends(get_optional_user)]


def user_rate_limit(scope: str, limit: int, window_seconds: int = 60):
    """Per-user request limit."""

    def check(user: CurrentUser) -> None:
        enforce(f"{scope}:user:{user.id}", limit, window_seconds, shared=False)

    return check


def limit_writes(request: Request, user: CurrentUser) -> None:
    """One budget per person for everything they save in trips: far above what
    a person does, a ceiling for scripts. Reads aren't counted."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        enforce(f"write:user:{user.id}", limit=120, window_seconds=60, shared=False)
