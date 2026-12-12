from fastapi import Response

from app.core.config import get_settings
from app.services.auth_service import IssuedSession

# The refresh cookie is only ever sent to the auth endpoints.
REFRESH_COOKIE_PATH = "/api/v1/auth"


def set_refresh_cookie(response: Response, session: IssuedSession) -> None:
    settings = get_settings()
    response.set_cookie(
        key=settings.refresh_cookie_name,
        value=session.refresh_token,
        # Without "Remember me" this is a browser-session cookie (no Max-Age).
        max_age=session.refresh_max_age if session.remember_me else None,
        path=REFRESH_COOKIE_PATH,
        domain=settings.cookie_domain,
        secure=bool(settings.cookie_secure),
        httponly=True,
        samesite=settings.cookie_samesite,
    )


def clear_refresh_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        key=settings.refresh_cookie_name,
        path=REFRESH_COOKIE_PATH,
        domain=settings.cookie_domain,
        secure=bool(settings.cookie_secure),
        httponly=True,
        samesite=settings.cookie_samesite,
    )
