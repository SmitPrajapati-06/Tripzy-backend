from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Response, status
from fastapi.responses import JSONResponse

from app.api.cookies import clear_refresh_cookie, set_refresh_cookie
from app.api.deps import DbSession, get_client_info, get_email_scheduler, require_client_header
from app.core.config import get_settings
from app.core.exceptions import AppError, error_body
from app.core.rate_limit import RateLimit
from app.schemas.auth import (
    EmailRequest,
    LoginRequest,
    MessageResponse,
    RegisterRequest,
    RegisterResponse,
    ResetPasswordRequest,
    TokenResponse,
    VerifyEmailRequest,
    VerifyEmailResponse,
)
from app.schemas.user import UserRead
from app.services.auth_service import AuthService, ClientInfo, EmailScheduler, IssuedSession

router = APIRouter(prefix="/auth", tags=["Authentication"])

_settings = get_settings()
RefreshCookie = Annotated[str | None, Cookie(alias=_settings.refresh_cookie_name, include_in_schema=False)]
Client = Annotated[ClientInfo, Depends(get_client_info)]
Mailer = Annotated[EmailScheduler, Depends(get_email_scheduler)]

ERROR_RESPONSES = {
    400: {"description": "Invalid or expired token / bad request"},
    401: {"description": "Not authenticated"},
    422: {"description": "Validation error"},
    429: {"description": "Rate limited"},
}


def token_response(response: Response, session: IssuedSession) -> TokenResponse:
    set_refresh_cookie(response, session)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(
        access_token=session.access_token,
        expires_in=session.expires_in,
        user=UserRead.model_validate(session.user),
    )


@router.post(
    "/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Email already registered"}, **ERROR_RESPONSES},
    dependencies=[Depends(RateLimit("register", limit=5, window_seconds=3600))],
)
def register(body: RegisterRequest, db: DbSession, mailer: Mailer) -> RegisterResponse:
    """Create an account and email a verification link. The account cannot sign
    in until the email is verified."""
    user = AuthService(db, mailer).register(full_name=body.full_name, email=body.email, password=body.password)
    return RegisterResponse(
        message="Account created. Check your inbox to verify your email.", email=user.email
    )


@router.post(
    "/login",
    response_model=TokenResponse,
    responses={403: {"description": "Email not verified or account inactive"}, **ERROR_RESPONSES},
    dependencies=[Depends(RateLimit("login", limit=20, window_seconds=300))],
)
def login(body: LoginRequest, response: Response, db: DbSession, client: Client) -> TokenResponse:
    """Returns a short-lived access token and sets the HttpOnly refresh cookie."""
    session = AuthService(db).login(
        email=body.email, password=body.password, remember_me=body.remember_me, client=client
    )
    return token_response(response, session)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses=ERROR_RESPONSES,
    dependencies=[
        Depends(require_client_header),
        Depends(RateLimit("refresh", limit=60, window_seconds=300)),
    ],
)
def refresh(response: Response, db: DbSession, client: Client, refresh_cookie: RefreshCookie = None):
    """Rotate the refresh cookie and issue a new access token."""
    try:
        session = AuthService(db).refresh(refresh_cookie, client)
    except AppError as exc:
        error = JSONResponse(
            status_code=exc.status_code, content=error_body(exc.code, exc.message), headers=exc.headers
        )
        if exc.code != "refresh_conflict":
            clear_refresh_cookie(error)  # the cookie is dead; remove it from the browser
        return error
    return token_response(response, session)


@router.post(
    "/logout",
    response_model=MessageResponse,
    dependencies=[Depends(require_client_header)],
)
def logout(response: Response, db: DbSession, refresh_cookie: RefreshCookie = None) -> MessageResponse:
    """Revoke this device's session and clear the refresh cookie. Idempotent."""
    AuthService(db).logout(refresh_cookie)
    clear_refresh_cookie(response)
    return MessageResponse(message="You have been signed out.")


@router.post(
    "/verify-email",
    response_model=VerifyEmailResponse,
    responses={409: {"description": "New email already taken"}, **ERROR_RESPONSES},
    dependencies=[Depends(RateLimit("verify", limit=20, window_seconds=900))],
)
def verify_email(body: VerifyEmailRequest, db: DbSession, mailer: Mailer) -> VerifyEmailResponse:
    """Consume a single-use verification token (registration or email change)."""
    user, email_changed = AuthService(db, mailer).verify_email(body.token)
    message = "Your new email address is confirmed." if email_changed else "Your email is verified. Welcome to Tripzy!"
    return VerifyEmailResponse(message=message, email=user.email, email_changed=email_changed)


@router.post(
    "/resend-verification",
    response_model=MessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=ERROR_RESPONSES,
    dependencies=[Depends(RateLimit("resend", limit=5, window_seconds=900))],
)
def resend_verification(body: EmailRequest, db: DbSession, mailer: Mailer) -> MessageResponse:
    """Always returns the same response, whether or not the email is registered."""
    return MessageResponse(message=AuthService(db, mailer).resend_verification(body.email))


@router.post(
    "/forgot-password",
    response_model=MessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=ERROR_RESPONSES,
    dependencies=[Depends(RateLimit("forgot", limit=5, window_seconds=900))],
)
def forgot_password(body: EmailRequest, db: DbSession, client: Client, mailer: Mailer) -> MessageResponse:
    """Always returns the same response, whether or not the email is registered."""
    return MessageResponse(message=AuthService(db, mailer).forgot_password(body.email, client))


@router.post(
    "/reset-password",
    response_model=MessageResponse,
    responses=ERROR_RESPONSES,
    dependencies=[Depends(RateLimit("reset", limit=10, window_seconds=900))],
)
def reset_password(body: ResetPasswordRequest, db: DbSession) -> MessageResponse:
    """Set a new password with a single-use reset token. Signs out all devices."""
    AuthService(db).reset_password(body.token, body.new_password)
    return MessageResponse(message="Your password has been reset. Sign in with your new password.")
