"""Logging setup and the request id every log line carries.

``LOG_FORMAT=json`` (the default in production) writes one JSON object per
line, ready for any log collector; ``text`` is easier to read locally.
"""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

# Secrets that could end up in an exception message: ?token=… and Bearer ….
_SECRETS = re.compile(r"((?:token|password|secret|authorization)[\"']?\s*[=:]\s*[\"']?|bearer\s+)[\w\-.~+/=]+", re.IGNORECASE)
_FIELDS = ("method", "path", "status", "duration_ms")


def redact(text: str) -> str:
    return _SECRETS.sub(r"\1[redacted]", text)


class _RequestId(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
            "request_id": getattr(record, "request_id", "-"),
        }
        entry |= {name: getattr(record, name) for name in _FIELDS if hasattr(record, name)}
        if record.exc_info:
            entry["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(entry, default=str)


def configure_logging(level: str, fmt: str) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(_RequestId())
    handler.setFormatter(
        JsonFormatter()
        if fmt == "json"
        else logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s]: %(message)s")
    )
    handler.set_name("tripzy")
    root = logging.getLogger()
    root.setLevel(level.upper())
    if any(h.get_name() == "tripzy" for h in root.handlers):
        return
    root.addHandler(handler)
