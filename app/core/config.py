"""Application configuration.

All configuration comes from environment variables (or a local ``.env`` file in
development). Nothing secret is hardcoded here; required values have no default
so the application refuses to start when they are missing.
"""

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["development", "test", "production"]
MailBackend = Literal["smtp", "file", "memory"]
SameSite = Literal["lax", "strict", "none"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- General -------------------------------------------------------------
    app_name: str = "Tripzy"
    environment: Environment = "development"
    api_v1_prefix: str = "/api/v1"
    frontend_url: str = "http://localhost:5173"
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["http://localhost:5173"])
    log_level: str = "INFO"
    log_format: Literal["json", "text"] | None = None  # default: json in production, text elsewhere

    # --- Database ------------------------------------------------------------
    database_url: str
    database_echo: bool = False
    # Per API process. Neon limits connections: processes x (pool + overflow) must stay below it.
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    # uvicorn reads WEB_CONCURRENCY too; see _check_consistency.
    web_concurrency: int = Field(default=1, ge=1, le=64)

    # --- JWT / sessions ------------------------------------------------------
    jwt_secret_key: str = Field(min_length=32)
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_issuer: str = "tripzy-api"
    access_token_expire_minutes: int = Field(default=15, ge=1, le=60)
    # Refresh session lifetime without "Remember me" (sliding, renewed on refresh).
    session_refresh_ttl_hours: int = Field(default=12, ge=1, le=72)
    # Refresh session lifetime with "Remember me" (sliding, renewed on refresh).
    remember_me_refresh_ttl_days: int = Field(default=30, ge=1, le=90)
    # A rotated refresh token presented again within this window is treated as a
    # benign race (e.g. two tabs refreshing at once) instead of token theft.
    refresh_reuse_grace_seconds: int = Field(default=10, ge=0, le=60)

    # --- Refresh cookie ------------------------------------------------------
    refresh_cookie_name: str = "tripzy_refresh"
    cookie_secure: bool | None = None  # defaults to True in production
    cookie_samesite: SameSite = "strict"
    cookie_domain: str | None = None

    # --- One-time tokens ----------------------------------------------------
    email_verification_token_expire_hours: int = Field(default=24, ge=1, le=168)
    password_reset_token_expire_minutes: int = Field(default=30, ge=5, le=240)

    # --- Trip invitations (Phase 3) ----------------------------------------
    invitation_email_expire_days: int = Field(default=7, ge=1, le=30)
    invitation_link_default_expire_days: int = Field(default=7, ge=1, le=30)
    invitation_link_default_max_uses: int = Field(default=25, ge=1, le=500)
    # Minimum time between two sends of the same email invitation, and the cap.
    invitation_resend_cooldown_seconds: int = Field(default=60, ge=0, le=3600)
    invitation_max_sends: int = Field(default=5, ge=1, le=20)

    # --- Expenses (Phase 4) --------------------------------------------------
    # Largest single expense, in minor units (paise). Default ₹1,00,00,000 (1 crore).
    expense_max_amount_minor: int = Field(default=1_000_000_000, ge=100, le=100_000_000_000_000)

    # --- Notifications (Phase 7) ---------------------------------------------
    notification_retention_days: int = Field(default=180, ge=7, le=3650)

    # --- Real-time (Phase 7) -------------------------------------------------
    # memory: one API process only. postgres: any number (LISTEN/NOTIFY).
    # off: no live connections; browsers check for changes every few seconds instead.
    realtime_backend: Literal["memory", "postgres", "off"] = "memory"
    # Direct (non-pooled) connection for LISTEN; defaults to DATABASE_URL.
    realtime_database_url: str | None = None
    # A logged-out session receives no events after at most this long.
    realtime_session_check_seconds: int = Field(default=60, ge=0, le=600)

    # --- Email ---------------------------------------------------------------
    mail_backend: MailBackend = "file"
    mail_from: str = "no-reply@tripzy.local"
    mail_from_name: str = "Tripzy"
    mail_outbox_dir: str = ".dev_mail"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_use_starttls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: int = 15

    # --- Rate limiting -------------------------------------------------------
    rate_limit_enabled: bool = True
    # memory: each process counts for itself. database: one count for all of them.
    rate_limit_backend: Literal["memory", "database"] = "memory"

    # --- Hosting -------------------------------------------------------------
    vercel: bool = False  # Vercel sets VERCEL=1
    # Shared with the frontend's proxy (frontend/middleware.js), which then may say
    # who the visitor is. Without it everybody behind that proxy has one address.
    proxy_secret: str | None = Field(default=None, min_length=32)
    # Lets a scheduler call /api/v1/cron/*.
    cron_secret: str | None = Field(default=None, min_length=16)

    @field_validator("proxy_secret", "cron_secret", "realtime_database_url", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("database_url")
    @classmethod
    def _normalize_database_url(cls, value: str) -> str:
        """Use the psycopg (v3) driver for any plain PostgreSQL URL."""
        value = value.strip()
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix):]
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip().startswith("["):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("frontend_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @model_validator(mode="after")
    def _check_consistency(self) -> "Settings":
        if self.cookie_secure is None:
            self.cookie_secure = self.environment == "production"
        if self.cookie_samesite == "none" and not self.cookie_secure:
            raise ValueError("COOKIE_SAMESITE=none requires COOKIE_SECURE=true")
        if self.mail_backend == "smtp" and not self.smtp_host:
            raise ValueError("MAIL_BACKEND=smtp requires SMTP_HOST to be set")
        if self.smtp_use_ssl and self.smtp_use_starttls:
            raise ValueError("Use either SMTP_USE_SSL or SMTP_USE_STARTTLS, not both")
        if self.environment == "production":
            if self.mail_backend != "smtp":
                raise ValueError("Production requires MAIL_BACKEND=smtp")
            if self.database_url.startswith("sqlite"):
                raise ValueError("Production requires a PostgreSQL DATABASE_URL")
            self._check_production()
        if self.realtime_backend == "postgres" and not self.database_url.startswith("postgresql"):
            raise ValueError("REALTIME_BACKEND=postgres requires a PostgreSQL DATABASE_URL")
        if self.mail_backend == "memory" and self.environment != "test":
            raise ValueError("MAIL_BACKEND=memory is only allowed in the test environment")
        return self

    def _check_production(self) -> None:
        """Refuse to start with settings that are only safe on a developer's machine."""
        if not self.frontend_url.startswith("https://"):
            raise ValueError("Production requires FRONTEND_URL to be an https:// address (emails link to it)")
        for origin in self.cors_origins:
            if not origin.startswith("https://") or "*" in origin or origin.rstrip("/") != origin:
                raise ValueError("Production requires every CORS_ORIGINS entry to be an exact https:// origin")
        if not self.cookie_secure:
            raise ValueError("Production requires COOKIE_SECURE=true")
        if not self.rate_limit_enabled:
            raise ValueError("Production requires RATE_LIMIT_ENABLED=true")
        if "generate-a-long-random-secret" in self.jwt_secret_key or len(set(self.jwt_secret_key)) < 10:
            raise ValueError("Production requires a randomly generated JWT_SECRET_KEY")
        if self.web_concurrency > 1 and self.realtime_backend == "memory":
            raise ValueError("WEB_CONCURRENCY above 1 requires REALTIME_BACKEND=postgres (live updates would be lost)")
        if self.vercel:
            # Vercel runs any number of short-lived copies of the API: nothing may live in one's memory.
            if self.realtime_backend == "memory":
                raise ValueError("On Vercel set REALTIME_BACKEND=off (recommended) or postgres: live updates would be lost")
            if self.rate_limit_backend == "memory":
                raise ValueError("On Vercel set RATE_LIMIT_BACKEND=database: copies of the API don't share memory")
            if "neon.tech" in self.database_url and "-pooler." not in self.database_url:
                raise ValueError("On Vercel DATABASE_URL must be Neon's pooled address (its host contains -pooler)")

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


class ConfigurationError(RuntimeError):
    pass


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()  # type: ignore[call-arg]
    except ValidationError as exc:
        problems = "\n".join(
            f"  - {'.'.join(str(p) for p in err['loc']).upper() or 'SETTINGS'}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigurationError(
            "Tripzy backend configuration is incomplete or invalid:\n"
            f"{problems}\n"
            "Copy backend/.env.example to backend/.env and fill in the values (see README.md)."
        ) from None
