"""Runtime configuration inspection, drift detection, and safe hot reload.

The MCP is often long-lived while its operators edit a mounted ``.env`` file.
This module makes that drift explicit and applies only the subset of settings
that is safe to change without rebuilding the MCP tool registry, transport
middleware, or authentication middleware. Secret material is never part of the
settings snapshot and security-sensitive values are redacted before returning.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import ValidationError

from core.config import (
    GitHubProjectSettings,
    configured_config_file,
    get_settings,
    install_runtime_settings,
)

SENSITIVE_FIELDS = frozenset(
    {"client_key", "allowed_token_prefixes", "otel_exporter_endpoint", "server_instructions"}
)

# Keys in this set are consumed at call time by tools/services and can therefore
# be replaced safely in a long-lived process. Transport, authentication,
# logging, access-level, tool-profile and registry settings are deliberately
# excluded: those are fixed at server construction time and require restart.
HOT_RELOADABLE_FIELDS = frozenset(
    {
        "org_name",
        "repo_name",
        "project_number",
        "project_numbers",
        "owner_type",
        "scope_lock",
        "write_branch_prefixes",
        "write_path_prefixes",
        "allowed_github_workflow_paths",
        "allowed_github_config_paths",
        "publish_max_files_per_commit",
        "publish_max_commit_bytes",
        "publish_operations_dir",
        "protected_write_paths",
        "allow_workflow_write_with_confirmation",
        "require_protected_write_confirmation",
        "publish_audit_enabled",
        "validate_auth_on_startup",
        "timeout_seconds",
        "retry_delay_seconds",
        "retry_attempts",
        "circuit_breaker_failures",
        "circuit_breaker_reset_seconds",
        "max_concurrent_requests",
        "resource_cache_ttl_seconds",
        "cache_ttl_hours",
        "cache_path",
        "max_items",
        "page_size",
        "max_cli_output_chars",
        "backend_assignee",
        "frontend_assignee",
        "estimate_min",
        "estimate_max",
        "estimate_granularity",
        "default_due_days",
        "default_estimate",
        "default_priority",
        "default_area",
        "default_work_type",
        "enforce_fields",
    }
)


def _env_names(field_name: str, field: Any) -> tuple[str, ...]:
    """Return environment variable names accepted for one settings field."""
    alias = getattr(field, "validation_alias", None)
    if isinstance(alias, str) and alias:
        return (alias,)
    return (f"GH_PROJECT_{field_name.upper()}",)


def _field_values_from_file(values: dict[str, str | None]) -> dict[str, str]:
    """Map recognized dotenv keys to settings constructor keyword values."""
    mapped: dict[str, str] = {}
    for field_name, field in GitHubProjectSettings.model_fields.items():
        if field_name == "config_file":
            continue
        for env_name in _env_names(field_name, field):
            raw = values.get(env_name)
            if raw is not None:
                mapped[field_name] = raw
                break
    return mapped


def _jsonable(value: Any) -> Any:
    """Convert settings values to deterministic secret-free JSON values."""
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def effective_config_snapshot(settings: GitHubProjectSettings | None = None) -> dict[str, Any]:
    """Return the effective configuration with sensitive fields redacted."""
    settings = settings or get_settings()
    values: dict[str, Any] = {}
    for field_name in sorted(GitHubProjectSettings.model_fields):
        if field_name in SENSITIVE_FIELDS:
            raw = getattr(settings, field_name, None)
            values[field_name] = "<configured>" if raw else "<empty>"
        else:
            values[field_name] = _jsonable(getattr(settings, field_name))
    return values


def config_fingerprint(settings: GitHubProjectSettings | None = None) -> str:
    """Return a stable fingerprint of the secret-free effective configuration."""
    payload = json.dumps(effective_config_snapshot(settings), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def config_source_metadata() -> dict[str, Any]:
    """Return source-file metadata without reading secrets into memory."""
    path = configured_config_file()
    exists = path.exists()
    stat = path.stat() if exists else None
    return {
        "path": str(path),
        "exists": exists,
        "mtime": stat.st_mtime if stat else None,
        "size_bytes": stat.st_size if stat else 0,
        "override_variable": "GH_PROJECT_CONFIG_FILE",
    }


def _load_file(path: Path) -> dict[str, str | None]:
    if not path.exists():
        return {}
    return dict(dotenv_values(path))


def _redact_validation_error(error: str, raw_values: dict[str, str | None]) -> str:
    """Remove credential-like file values from parser/validation output."""
    redacted = error
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "MCP_CLIENT_KEY", "MCP_ALLOWED_TOKEN_PREFIXES"):
        value = raw_values.get(key)
        if value:
            redacted = redacted.replace(value, "<redacted>")
    return re.sub(r"(?:ghp|gho|ghs|ghu)_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}", "<redacted>", redacted)


def _candidate_from_file(path: Path) -> tuple[GitHubProjectSettings | None, dict[str, str], str | None]:
    """Build a candidate using file values as explicit high-precedence input.

    Passing file values as constructor input makes the intent explicit and lets
    drift inspection compare the file even when a process environment variable
    shadows it. Sensitive settings are parsed only so drift can be reported as
    redacted restart-required changes; they are never hot-swapped or returned.
    """
    raw_values = _load_file(path)
    kwargs = _field_values_from_file(raw_values)
    try:
        candidate = GitHubProjectSettings(_env_file=path, **kwargs)
    except ValidationError as exc:
        return None, kwargs, _redact_validation_error(str(exc), raw_values)
    except ValueError as exc:
        return None, kwargs, _redact_validation_error(str(exc), raw_values)
    return candidate, kwargs, None


def _same(left: Any, right: Any) -> bool:
    return _jsonable(left) == _jsonable(right)


def inspect_config_drift() -> dict[str, Any]:
    """Compare the live settings object with the configuration file on disk.

    The result distinguishes three operator-actionable states:
    ``hot_reload_available``, ``env_shadowed`` (the process environment wins;
    redeploy/restart with a changed environment), and ``restart_required``
    (the key is consumed while building the server and cannot be hot-swapped).
    """
    settings = get_settings()
    source = config_source_metadata()
    path = Path(source["path"])
    if not source["exists"]:
        return {
            "source": source,
            "config_valid": True,
            "in_sync": True,
            "requires_reload": False,
            "requires_restart": False,
            "changes": [],
            "message": "No configuration file exists at the configured source; environment-only configuration is assumed.",
        }

    raw_values = _load_file(path)
    candidate, mapped, error = _candidate_from_file(path)
    if candidate is None:
        return {
            "source": source,
            "config_valid": False,
            "in_sync": False,
            "requires_reload": False,
            "requires_restart": False,
            "changes": [],
            "validation_error": error,
            "message": "The configuration file exists but is invalid; fix it before reloading.",
        }

    changes: list[dict[str, Any]] = []
    # Compare every settings field, not only keys currently present in the
    # file. Removing a key is itself drift when the running process originally
    # loaded a non-default value from that key: absence means "fall back to
    # environment/default", not "keep the old file value forever".
    for field_name in sorted(GitHubProjectSettings.model_fields):
        if field_name == "config_file":
            continue
        field = GitHubProjectSettings.model_fields[field_name]
        env_name = _env_names(field_name, field)[0]
        raw_file_value = raw_values.get(env_name)
        current_value = getattr(settings, field_name)
        desired_value = getattr(candidate, field_name)
        if _same(current_value, desired_value):
            continue
        env_value = os.environ.get(env_name)
        env_shadowed = env_value is not None and env_value != raw_file_value
        sensitive = field_name in SENSITIVE_FIELDS
        hot = field_name in HOT_RELOADABLE_FIELDS and not env_shadowed
        action = "hot_reload_available" if hot else "env_shadowed" if env_shadowed else "restart_required"
        changes.append(
            {
                "field": field_name,
                "config_key": env_name,
                "action": action,
                "effective_value": "<redacted>" if sensitive else _jsonable(current_value),
                "file_value": "<redacted>" if sensitive else _jsonable(desired_value),
                "env_shadowed": env_shadowed,
                "requires_reload": hot,
                "requires_restart": not hot,
                "remediation": (
                    f"Run reload_config; '{env_name}' is hot-reloadable."
                    if hot
                    else (
                        f"Update the process environment or remove the shadowing '{env_name}' value, then restart the container."
                        if env_shadowed
                        else f"Restart the MCP process/container; '{env_name}' is fixed when the server registry or middleware is built."
                    )
                ),
            }
        )

    requires_reload = any(change["requires_reload"] for change in changes)
    requires_restart = any(change["requires_restart"] for change in changes)
    return {
        "source": source,
        "config_valid": True,
        "in_sync": not changes,
        "requires_reload": requires_reload,
        "requires_restart": requires_restart,
        "changes": changes,
        "message": (
            "Configuration file matches the effective runtime configuration."
            if not changes
            else "Configuration drift detected; inspect changes for exact remediation."
        ),
    }


async def reload_runtime_config(*, acknowledge_restart_required: bool = False) -> dict[str, Any]:
    """Hot-apply the safe subset of the configuration file.

    The returned object is intentionally explicit about keys that could not be
    applied. Reload never mutates transport, registry, authentication or
    security middleware; those keys are reported as restart-required.
    """
    before = inspect_config_drift()
    if not before["source"]["exists"]:
        return {
            "applied": [],
            "skipped": [],
            "requires_restart": [],
            "drift_before": before,
            "drift_after": before,
            "message": "No configuration file exists; nothing was reloaded.",
        }
    if not before["config_valid"]:
        return {
            "applied": [],
            "skipped": [],
            "requires_restart": [],
            "drift_before": before,
            "drift_after": before,
            "message": "Configuration file is invalid; nothing was reloaded.",
        }

    source_path = Path(before["source"]["path"])
    candidate, _mapped, error = _candidate_from_file(source_path)
    if candidate is None:
        before["config_valid"] = False
        before["validation_error"] = error
        return {
            "applied": [],
            "skipped": [],
            "requires_restart": [],
            "drift_before": before,
            "drift_after": before,
            "message": "Configuration file is invalid; nothing was reloaded.",
        }

    current = get_settings()
    skipped = [change for change in before["changes"] if change["action"] == "env_shadowed"]
    restart_required = [change for change in before["changes"] if change["action"] == "restart_required"]
    if restart_required and not acknowledge_restart_required:
        return {
            "applied": [],
            "skipped": skipped,
            "requires_restart": restart_required,
            "drift_before": before,
            "drift_after": before,
            "message": (
                "Restart-required configuration changes are present; no partial hot reload was applied. "
                "Review them and rerun reload_config with acknowledge_restart_required=true, or restart first."
            ),
        }
    apply_fields = {
        change["field"]
        for change in before["changes"]
        if change["action"] == "hot_reload_available"
    }
    # Preserve every non-hot value exactly as currently effective. This prevents
    # a file edit to MCP_ACCESS_LEVEL, transport or middleware settings from
    # silently mutating a long-lived server boundary.
    frozen_values = {
        field_name: getattr(current, field_name)
        for field_name in GitHubProjectSettings.model_fields
        if field_name not in HOT_RELOADABLE_FIELDS
    }
    env_shadowed_fields = {change["field"] for change in skipped}
    hot_values = {
        field_name: getattr(candidate, field_name)
        for field_name in apply_fields
        if field_name not in env_shadowed_fields
    }
    reloaded = candidate.model_copy(update={**hot_values, **frozen_values})
    install_runtime_settings(reloaded)

    # Cached resource metadata is configuration-scoped and must not survive a
    # target, TTL or fence change. Project metadata persisted on disk remains
    # namespaced by target and is safe to reuse.
    from clients.resource_cache import clear as clear_resource_cache

    clear_resource_cache()
    after = inspect_config_drift()
    return {
        "applied": sorted(apply_fields),
        "skipped": skipped,
        "requires_restart": restart_required,
        "drift_before": before,
        "drift_after": after,
        "message": (
            f"Reloaded {len(apply_fields)} hot configuration key(s)."
            if apply_fields
            else "No hot configuration changes were available to apply."
        ),
    }


__all__ = [
    "HOT_RELOADABLE_FIELDS",
    "SENSITIVE_FIELDS",
    "config_fingerprint",
    "config_source_metadata",
    "effective_config_snapshot",
    "inspect_config_drift",
    "reload_runtime_config",
]
