"""Persistent recovery records for secure publishing operations.

Records intentionally contain metadata and hashes, never file contents, patches,
tokens, or request headers. They allow an agent to reconcile an operation whose
network result became unknown instead of blindly retrying a mutation.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.config import get_settings
from core.hardening import atomic_write_json

_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,120}$")


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp for operation records."""
    return datetime.now(timezone.utc).isoformat()


def validate_operation_id(value: str) -> str:
    """Validate or generate a safe operation id used as a local file name."""
    operation_id = (value or "").strip()
    if not operation_id:
        raise ValueError("operation_id must not be empty")
    if not _OPERATION_ID_RE.fullmatch(operation_id):
        raise ValueError("operation_id must be 3-121 safe characters (letters, digits, '.', '_', '-')")
    return operation_id


def fingerprint_payload(payload: dict[str, Any]) -> str:
    """Return a stable SHA-256 fingerprint for an idempotent publish request."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def generated_operation_id(payload: dict[str, Any]) -> str:
    """Generate a deterministic operation id from secret-free request metadata."""
    return f"pub-{fingerprint_payload(payload)[:24]}"


class PublishOperationStore:
    """JSON-file backed store for publish operation recovery metadata."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or get_settings().publish_operations_path()

    def _path(self, operation_id: str) -> Path:
        safe = validate_operation_id(operation_id).replace(":", "_")
        return self.directory / f"{safe}.json"

    def load(self, operation_id: str) -> dict[str, Any] | None:
        """Load one operation record, returning None only when it is absent.

        A malformed record is fail-closed: treating it as absent could make an
        idempotent caller repeat a mutation whose remote outcome is unknown.
        """
        path = self._path(operation_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"publish operation record '{operation_id}' is unreadable or malformed") from exc
        if not isinstance(data, dict):
            raise ValueError(f"publish operation record '{operation_id}' is malformed")
        return data

    def save(self, record: dict[str, Any]) -> None:
        """Persist one operation record atomically with owner-only permissions."""
        operation_id = validate_operation_id(str(record.get("operation_id", "")))
        payload = {**record, "operation_id": operation_id, "updated_at": utc_now()}
        payload.setdefault("created_at", payload["updated_at"])
        atomic_write_json(self._path(operation_id), payload)

    def compare_fingerprint(self, record: dict[str, Any], fingerprint: str) -> bool:
        """Return whether a loaded record belongs to the same logical request."""
        return record.get("request_fingerprint") == fingerprint


__all__ = [
    "PublishOperationStore",
    "fingerprint_payload",
    "generated_operation_id",
    "utc_now",
    "validate_operation_id",
]
