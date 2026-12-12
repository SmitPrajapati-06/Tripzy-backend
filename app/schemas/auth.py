from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, model_validator

from app.core.validation import normalize_full_name, validate_password_strength
from app.schemas.user import UserRead

StrongPassword = Annotated[str, Field(max_length=128), AfterValidator(validate_password_strength)]
FullName = Annotated[str, Field(max_length=200), AfterValidator(normalize_full_name)]
# Opaque tokens are 43-char URL-safe strings; bound the size to reject junk early.
OpaqueToken = Annotated[str, Field(min_length=20, max_length=128, pattern=r"^[A-Za-z0-9_\-]+$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class RegisterRequest(StrictModel):
    full_name: FullName
    email: EmailStr
    password: StrongPassword
    confirm_password: str = Field(max_length=128)

    @model_validator(mode="after")
    def _passwords_match(self) -> "RegisterRequest":
        if self.password != self.confirm_password:
            raise ValueError("Passwords do not match")
        return self


class LoginRequest(StrictModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    remember_me: bool = False


class EmailRequest(StrictModel):
    email: EmailStr


class VerifyEmailRequest(StrictModel):
    token: OpaqueToken


class ResetPasswordRequest(StrictModel):
    token: OpaqueToken
    new_password: StrongPassword
    confirm_password: str = Field(max_length=128)

    @model_validator(mode="after")
    def _passwords_match(self) -> "ResetPasswordRequest":
        if self.new_password != self.confirm_password:
            raise ValueError("Passwords do not match")
        return self


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Access-token lifetime in seconds")
    user: UserRead


class RegisterResponse(BaseModel):
    message: str
    email: EmailStr


class MessageResponse(BaseModel):
    message: str


class VerifyEmailResponse(BaseModel):
    message: str
    email: EmailStr
    email_changed: bool = False
