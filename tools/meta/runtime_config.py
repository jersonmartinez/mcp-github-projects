"""Runtime configuration, setup diagnostics, and platform capability tools."""

from __future__ import annotations

import json
import logging
import sys

from pydantic import BaseModel, Field

from core.access import AccessLevel, level_counts
from core.config import get_settings
from core.error_handling import handle_tool_error
from core.factory import get_service_factory
from core.project_scope import project_context
from core.runtime_config import (
    HOT_RELOADABLE_FIELDS,
    config_fingerprint,
    config_source_metadata,
    effective_config_snapshot,
    inspect_config_drift,
    reload_runtime_config,
)
from core.version import VERSION
from models.responses import ToolSuccess

logger = logging.getLogger(__name__)


class EmptyInput(BaseModel):
    """Input schema for a no-argument tool."""


class ReloadConfigInput(BaseModel):
    """Input schema for reload_config."""

    acknowledge_restart_required: bool = Field(
        default=False,
        description="Acknowledge restart-required keys so independent hot-safe keys may be applied without restarting first.",
    )


async def get_runtime_config(params: EmptyInput) -> dict:
    """Return effective non-secret runtime configuration and config-file drift.

    Values such as tokens are never present in MCP settings; security-sensitive
    settings are redacted. The response includes a stable fingerprint, the
    source file path, per-key drift actions, and whether reload or restart is
    required.
    """
    try:
        settings = get_settings()
        drift = inspect_config_drift()
        return ToolSuccess(
            data={
                "version": VERSION,
                "config": effective_config_snapshot(settings),
                "fingerprint": config_fingerprint(settings),
                "source": config_source_metadata(),
                "hot_reloadable_keys": sorted(HOT_RELOADABLE_FIELDS),
                "drift": drift,
                "secrets_note": "Tokens and security-sensitive values are never returned.",
            }
        ).model_dump()
    except Exception as exc:
        logger.error("Error in get_runtime_config: %s", exc)
        return handle_tool_error(exc, context="Get runtime config failed")


async def reload_config(params: ReloadConfigInput) -> dict:
    """Reload hot-safe non-secret configuration from the configured source file.

    Transport, authentication, registry, access-level, logging, and middleware
    settings are never hot-swapped. When those keys differ on disk the response
    names them and gives exact restart/remediation instructions. Environment
    variables that shadow file values are also reported explicitly.
    """
    try:
        result = await reload_runtime_config(acknowledge_restart_required=params.acknowledge_restart_required)
        return ToolSuccess(data=result).model_dump()
    except Exception as exc:
        logger.error("Error in reload_config: %s", exc)
        return handle_tool_error(exc, context="Reload config failed")


async def diagnose_setup(params: EmptyInput) -> dict:
    """Verify token, repository, project target, configuration, version, and capabilities.

    The tool returns a structured health report rather than throwing for normal
    operator misconfiguration. Network-dependent checks are explicit and never
    expose credentials.
    """
    checks: dict[str, dict] = {}

    def ok(name: str, **data) -> None:
        checks[name] = {"status": "ok", **data}

    def fail(name: str, code: str, message: str, remediation: str, **data) -> None:
        checks[name] = {"status": "failed", "code": code, "message": message, "remediation": remediation, **data}

    try:
        settings = get_settings()
    except Exception as exc:  # noqa: BLE001 - diagnostics must return an envelope
        logger.error("Invalid runtime configuration in diagnose_setup: %s", exc)
        return handle_tool_error(exc, context="Diagnose setup failed: invalid runtime configuration")
    try:
        token = await get_service_factory().token()
        ok("token", present=bool(token), value="<redacted>")
    except SystemExit as exc:
        fail(
            "token",
            "token_unavailable",
            f"token resolution exited with status {exc.code}",
            "Set GITHUB_TOKEN or GH_TOKEN with the required repository/project permissions.",
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic reports auth state
        fail("token", "token_unavailable", str(exc), "Set GITHUB_TOKEN or GH_TOKEN with the required repository/project permissions.")

    repo = f"{settings.org_name}/{settings.repo_name}"
    try:
        result = await get_service_factory().gh().run(["api", f"repos/{repo}"])
        payload = json.loads(result.stdout) if result.stdout.strip() else {}
        permissions = payload.get("permissions") if isinstance(payload, dict) else {}
        ok("repository", repository=repo, default_branch=payload.get("default_branch"), permissions=permissions)
    except Exception as exc:  # noqa: BLE001
        fail("repository", "repository_unavailable", str(exc), "Verify GH_PROJECT_ORG_NAME/GH_PROJECT_REPO_NAME and token repository access.", repository=repo)

    try:
        context = project_context()
        graphql = await get_service_factory().graphql()
        discovery = await get_service_factory().discovery_service(graphql, context=context)
        metadata = await discovery.get_cached_or_discover()
        ok("project_board", project_number=settings.project_number, project_id=metadata.project_id, fields=len(metadata.fields))
    except Exception as exc:  # noqa: BLE001
        fail("project_board", "project_board_unavailable", str(exc), "Verify GH_PROJECT_PROJECT_NUMBER(S), owner type, and Projects V2 access.", project_number=settings.project_number)

    drift = inspect_config_drift()
    checks["configuration"] = {
        "status": "ok" if drift["in_sync"] else "warning",
        "in_sync": drift["in_sync"],
        "requires_reload": drift["requires_reload"],
        "requires_restart": drift["requires_restart"],
        "changes": drift["changes"],
        "source": drift["source"],
    }
    level = AccessLevel.parse(settings.access_level)
    capabilities = {
        "access_level": level.value,
        "logical_levels": ["read", "write", "dangerous_write", "full"],
        "dangerous_write_enabled": level in {AccessLevel.DANGEROUS_WRITE, AccessLevel.FULL},
        "tool_exposure": level_counts(level),
        "tool_profile": settings.tool_profile,
    }
    status = "healthy" if all(check.get("status") == "ok" for check in checks.values()) else "degraded"
    return ToolSuccess(
        data={
            "status": status,
            "version": VERSION,
            "checks": checks,
            "capabilities": capabilities,
            "python": sys.version.split()[0],
        }
    ).model_dump()


async def get_capabilities(params: EmptyInput) -> dict:
    """Return server version, logical permission levels, and supported platform features."""
    try:
        settings = get_settings()
        level = AccessLevel.parse(settings.access_level)
        return ToolSuccess(
            data={
                "server": "github-project-management",
                "version": VERSION,
                "access_level": level.value,
                "permission_levels": {
                    "read": "Read-only GitHub operations and diagnostics.",
                    "write": "Reversible writes such as create/update/close/archive and normal governed commits.",
                    "dangerous_write": "Write-level exposure plus explicit confirmation for protected publishing; permanent deletes remain full-only.",
                    "full": "Backwards-compatible unrestricted level including permanent-delete tools, each with its own confirmation.",
                },
                "dangerous_write_enabled": level in {AccessLevel.DANGEROUS_WRITE, AccessLevel.FULL},
                "features": {
                    "runtime_config_inspection": True,
                    "runtime_config_hot_reload": True,
                    "config_drift_detection": True,
                    "setup_diagnostics": True,
                    "publish_plan_validation": True,
                    "repository_agent_policy": ".github/agent-policy.yaml",
                    "patch_preview": True,
                    "patch_commits": True,
                    "full_file_commits": True,
                    "automatic_commit_grouping": True,
                    "publish_operation_idempotency": True,
                    "publish_operation_recovery": True,
                    "protected_path_confirmation": True,
                    "audit_records": bool(settings.publish_audit_enabled),
                },
                "write_policy": {
                    "branch_prefixes": list(settings.branch_prefixes()),
                    "path_prefixes": list(settings.path_prefixes()),
                    "protected_write_globs": list(settings.protected_write_globs()),
                    "workflow_write_with_confirmation": bool(settings.allow_workflow_write_with_confirmation),
                },
                "tool_exposure": level_counts(level),
            }
        ).model_dump()
    except Exception as exc:
        logger.error("Error in get_capabilities: %s", exc)
        return handle_tool_error(exc, context="Get capabilities failed")


RUNTIME_CONFIG_TOOLS = [get_runtime_config, reload_config, diagnose_setup, get_capabilities]

__all__ = ["RUNTIME_CONFIG_TOOLS", *(fn.__name__ for fn in RUNTIME_CONFIG_TOOLS)]
