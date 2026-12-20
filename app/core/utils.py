from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime


def new_id(prefix: str) -> str:
    """Generate a prefixed unique identifier."""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(UTC)


def format_ts(dt: datetime | None) -> str | None:
    """Format a timezone-aware datetime as ISO-8601 UTC string."""
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utc_now_iso() -> str:
    """Return ISO-8601 UTC timestamp with millisecond precision."""
    return format_ts(utc_now()) or ""


def normalize_whitespace(text: str) -> str:
    """Trim and collapse internal whitespace for canonical request hashing."""
    return " ".join(text.strip().split())


def canonical_request_hash(
    *,
    question: str,
    callback_url: str,
    session_id: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 hash of a run submission payload."""
    canonical: dict[str, str] = {
        "question": normalize_whitespace(question),
        "callback_url": callback_url.strip(),
    }
    if session_id:
        canonical["session_id"] = session_id.strip()
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
