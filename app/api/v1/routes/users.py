from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.deps import CurrentAuth, CurrentUser, DbSession, get_client_info, get_email_scheduler
from app.api.v1.routes.auth import token_response
from app.schemas.auth import TokenResponse
from app.schemas.user import (
    ChangePasswordRequest,
    EmailChangeRequest,
    EmailChangeResponse,
    UserRead,
    UserUpdate,
)
from app.services.auth_service import ClientInfo, EmailScheduler
from app.services.user_service import UserService

router = APIRouter(
    prefix="/users",
    tags=["Users"],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Email not verified or account inactive"},
    },
)


@router.get("/me", response_model=UserRead)
def read_me(user: CurrentUser) -> UserRead:
    return UserRead.model_validate(user)


@router.patch("/me", response_model=UserRead, responses={422: {"description": "Validation error"}})
def update_me(body: UserUpdate, user: CurrentUser, db: DbSession) -> UserRead:
    """Update name and/or avatar. Send ``"avatar_id": null`` to clear the avatar."""
    return UserRead.model_validate(UserService(db).update_profile(user, body))


@router.post(
    "/me/change-password",
    response_model=TokenResponse,
    responses={400: {"description": "Current password incorrect"}, 429: {"description": "Rate limited"}},
)
def change_password(
    body: ChangePasswordRequest,
    auth: CurrentAuth,
    db: DbSession,
    response: Response,
    client: Annotated[ClientInfo, Depends(get_client_info)],
) -> TokenResponse:
    """Change the password. All other devices are signed out; this device
    receives a fresh session (new access token and refresh cookie)."""
    session = UserService(db).change_password(
        auth.user,
        current_password=body.current_password,
        new_password=body.new_password,
        session_id=auth.session_id,
        client=client,
    )
    return token_response(response, session)


@router.post(
    "/me/email-change",
    response_model=EmailChangeResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={400: {"description": "Current password incorrect"}, 409: {"description": "Email in use"}},
)
def request_email_change(
    body: EmailChangeRequest,
    user: CurrentUser,
    db: DbSession,
    mailer: Annotated[EmailScheduler, Depends(get_email_scheduler)],
) -> EmailChangeResponse:
    """Send a confirmation link to the new address. The email changes only after
    that link is opened (via ``POST /auth/verify-email``)."""
    pending = UserService(db, mailer).request_email_change(
        user, new_email=body.new_email, current_password=body.current_password
    )
    return EmailChangeResponse(
        message=f"We sent a confirmation link to {pending}. Your email changes once you open it.",
        pending_email=pending,
    )
