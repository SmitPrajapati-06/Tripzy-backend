import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, model_validator

from app.core.validation import normalize_full_name, validate_avatar_id, validate_password_strength


class UserRead(BaseModel):
    """Public representation of the current user. Never includes secrets."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str
    email: EmailStr
    avatar_id: str | None
    is_email_verified: bool
    email_verified_at: datetime | None
    status: str
    created_at: datetime
    updated_at: datetime
    password_changed_at: datetime | None
    last_login_at: datetime | None


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: Annotated[str, Field(max_length=200), AfterValidator(normalize_full_name)] | None = None
    avatar_id: Annotated[str, AfterValidator(validate_avatar_id)] | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "UserUpdate":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to update")
        if "full_name" in self.model_fields_set and self.full_name is None:
            raise ValueError("Name cannot be empty")
        return self


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: Annotated[str, Field(max_length=128), AfterValidator(validate_password_strength)]
    confirm_password: str = Field(max_length=128)

    @model_validator(mode="after")
    def _check(self) -> "ChangePasswordRequest":
        if self.new_password != self.confirm_password:
            raise ValueError("Passwords do not match")
        if self.new_password == self.current_password:
            raise ValueError("New password must be different from the current password")
        return self


class EmailChangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_email: EmailStr
    current_password: str = Field(min_length=1, max_length=128)


class EmailChangeResponse(BaseModel):
    message: str
    pending_email: EmailStr
