"""Secret-free audit records for protected publishing operations."""

from __future__ import annotations

from typing import Any

from core.config import get_settings
from core.context import current_request
from core.hardening import atomic_write_json
from services.publish_operations import utc_now


def audit_publish_event(
    *,
    operation_id: str,
    action: str,
    repository: str,
    branch: str,
    paths: list[str],
    protected_paths: list[str],
    confirmations: list[str],
    outcome: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write and return one JSON audit event without content or credentials.

    A best-effort local audit record is written below the publish operations
    directory. Audit failure never blocks the operation, because the GitHub-side
    mutation is already protected by confirmation and optimistic concurrency;
    the returned object tells the caller whether persistence succeeded.
    """
    settings = get_settings()
    ctx = current_request()
    event = {
        "timestamp": utc_now(),
        "operation_id": operation_id,
        "action": action,
        "repository": repository,
        "branch": branch,
        "paths_count": len(paths),
        "protected_paths": sorted(set(protected_paths)),
        "confirmations": sorted(set(confirmations)),
        "outcome": outcome,
        "correlation_id": ctx.correlation_id if ctx else None,
        "details": details or {},
    }
    event["content_note"] = "File contents, patches, tokens and headers are intentionally omitted."
    persisted = False
    if settings.publish_audit_enabled:
        try:
            directory = settings.publish_operations_path() / "audit"
            safe_operation_id = operation_id.replace(":", "_")
            path = directory / f"{event['timestamp'].replace(':', '-')}-{safe_operation_id}.json"
            atomic_write_json(path, event)
            persisted = True
        except OSError:
            persisted = False
    event["persisted"] = persisted
    return event


__all__ = ["audit_publish_event"]
