import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User


def normalize_email(email: str) -> str:
    return email.strip().lower()


class UserRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def get(self, user_id: uuid.UUID) -> User | None:
        return self.db.get(User, user_id)

    def get_by_email(self, email: str) -> User | None:
        return self.db.scalar(select(User).where(User.email == normalize_email(email)))

    def email_exists(self, email: str) -> bool:
        return self.db.scalar(select(User.id).where(User.email == normalize_email(email))) is not None

    def add(self, user: User) -> User:
        self.db.add(user)
        self.db.flush()
        return user
