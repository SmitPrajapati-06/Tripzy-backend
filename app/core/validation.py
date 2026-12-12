"""Shared input rules. The frontend mirrors these in src/utils/validation.js."""

import re
import unicodedata

# Avatars are local frontend assets; the backend only stores and validates the ID.
AVATAR_IDS: frozenset[str] = frozenset(f"avatar-{i:02d}" for i in range(1, 26))

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
NAME_MIN_LENGTH = 2
NAME_MAX_LENGTH = 80


def validate_password_strength(password: str) -> str:
    problems = []
    if len(password) < PASSWORD_MIN_LENGTH:
        problems.append(f"at least {PASSWORD_MIN_LENGTH} characters")
    if not re.search(r"[a-z]", password):
        problems.append("a lowercase letter")
    if not re.search(r"[A-Z]", password):
        problems.append("an uppercase letter")
    if not re.search(r"\d", password):
        problems.append("a number")
    if not re.search(r"[^A-Za-z0-9]", password):
        problems.append("a special character")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(f"Password must be at most {PASSWORD_MAX_LENGTH} characters")
    if problems:
        raise ValueError("Password must contain " + ", ".join(problems))
    return password


def normalize_full_name(name: str) -> str:
    name = unicodedata.normalize("NFC", name)
    if any(unicodedata.category(ch).startswith("C") for ch in name):
        raise ValueError("Name contains invalid characters")
    name = " ".join(name.split())
    if len(name) < NAME_MIN_LENGTH:
        raise ValueError(f"Name must be at least {NAME_MIN_LENGTH} characters")
    if len(name) > NAME_MAX_LENGTH:
        raise ValueError(f"Name must be at most {NAME_MAX_LENGTH} characters")
    if not re.search(r"[^\W\d_]", name):
        raise ValueError("Name must contain letters")
    return name


def validate_avatar_id(avatar_id: str | None) -> str | None:
    if avatar_id is not None and avatar_id not in AVATAR_IDS:
        raise ValueError("Unknown avatar")
    return avatar_id


# --- Free-text sanitisation (Phase 2) ---------------------------------------------
#
# Trip text is stored as plain text and always rendered as text (React escapes
# it), so HTML is not stripped; instead we remove control/invisible formatting
# characters, normalise Unicode and whitespace, and enforce lengths.

_ALLOWED_MULTILINE_CONTROLS = {"\n", "\t"}


def _strip_controls(value: str, keep: set[str] | frozenset[str] = frozenset()) -> str:
    return "".join(
        ch for ch in value if ch in keep or not unicodedata.category(ch).startswith("C")
    )


def normalize_single_line(value: str, *, field: str, min_length: int = 1, max_length: int) -> str:
    value = unicodedata.normalize("NFC", value)
    value = " ".join(_strip_controls(value).split())
    if len(value) < min_length:
        raise ValueError(f"{field} is required" if min_length == 1 else f"{field} must be at least {min_length} characters")
    if len(value) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return value


def normalize_multiline(value: str | None, *, field: str, max_length: int) -> str | None:
    if value is None:
        return None
    value = unicodedata.normalize("NFC", value).replace("\r\n", "\n").replace("\r", "\n")
    value = _strip_controls(value, _ALLOWED_MULTILINE_CONTROLS)
    lines = [line.rstrip() for line in value.split("\n")]
    value = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(value) > max_length:
        raise ValueError(f"{field} must be at most {max_length} characters")
    return value or None
