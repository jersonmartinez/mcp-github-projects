"""Secure publishing control plane for agent-driven GitHub writes.

These tools turn publication into an explicit pipeline: validate a plan before
writing, preview patch applicability, execute optimistic-concurrency commits
with idempotency metadata, and reconcile incomplete operations instead of
blindly retrying mutations. File contents and patches are never written to
logs, operation records, or audit events.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field, field_validator

from clients.gh_cli_client import CLIError
from core.access import resolve_repository
from core.audit import audit_publish_event
from core.config import configured_config_file, get_settings
from core.error_handling import build_error_response, handle_tool_error
from core.factory import get_service_factory
from core.hardening import bounded_text
from models.responses import ToolSuccess
from services.publish_policy import (
    RepositoryPolicy,
    branch_policy_rejection,
    effective_branch_policy,
    fetch_raw_file as _fetch_raw_file,
)
from services.publish_operations import (
    PublishOperationStore,
    fingerprint_payload,
    generated_operation_id,
    validate_operation_id,
)
from tools.repository_content import (
    _CREATE_COMMIT,
    _api,
    _apply_hunks,
    _check_branch,
    _clean_path,
    _default_branch,
    _parse_unified_patch,
    FileChange,
)

MAX_PUBLISH_PATHS = 200
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
_CONVENTIONAL_RE = re.compile(r"^(build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)(\([^)]+\))?!?: .+")
_OPERATION_LOCKS: dict[str, asyncio.Lock] = {}


def _operation_lock(operation_id: str) -> asyncio.Lock:
    """Serialize same-key idempotency decisions inside this MCP process."""
    return _OPERATION_LOCKS.setdefault(operation_id, asyncio.Lock())


def _structured_validation_error(
    message: str,
    *,
    code: str,
    remediation: str,
    details: dict[str, Any] | None = None,
    config_key: str | None = None,
    effective_value: Any = None,
    expected_value: Any = None,
    requires_reload: bool | None = None,
    requires_restart: bool | None = None,
) -> dict:
    """Build a validation error with machine-readable publishing context."""
    return build_error_response(
        error_type="validation",
        message=message,
        suggestion=remediation,
        code=code,
        remediation=remediation,
        config_path=str(configured_config_file()) if config_key else None,
        config_key=config_key,
        effective_value=effective_value,
        expected_value=expected_value,
        requires_reload=requires_reload,
        requires_restart=requires_restart,
        details=details or {},
    )


def _sha256_text(value: str) -> str:
    """Hash text for comparison without storing the content itself."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def _branch_head(repo: str, branch: str) -> str | None:
    """Return a branch head SHA, or None when the branch does not exist."""
    try:
        data = await _api(f"repos/{repo}/git/ref/heads/{quote(branch, safe='/')}")
    except CLIError as exc:
        text = f"{exc} {exc.stderr}".lower()
        if exc.return_code in {1, 404} and ("404" in text or "not found" in text):
            return None
        raise
    return ((data or {}).get("object") or {}).get("sha") if isinstance(data, dict) else None


async def _open_pr_for_branch(repo: str, branch: str) -> dict[str, Any] | None:
    """Return the first open PR for a same-owner branch, when one exists."""
    owner = repo.split("/", 1)[0]
    data = await _api(f"repos/{repo}/pulls?state=open&head={quote(owner, safe='')}:{quote(branch, safe='')}&per_page=1")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


def _entry_bytes(entry: dict[str, Any]) -> int:
    """Estimate one publish entry's byte cost without exposing content."""
    return int(entry.get("bytes", 0))


def _build_commit_plan(
    entries: list[dict[str, Any]],
    *,
    max_files: int,
    max_bytes: int,
    message: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build greedy commit groups bounded by file count and payload bytes."""
    blockers: list[dict[str, Any]] = []
    for entry in entries:
        if _entry_bytes(entry) > max_bytes:
            blockers.append(
                {
                    "code": "file_exceeds_commit_byte_limit",
                    "message": f"'{entry['path']}' is {entry['bytes']} bytes, above the per-commit limit of {max_bytes}.",
                    "remediation": "Split or reduce that file change; a single file cannot be split across commits safely.",
                    "path": entry["path"],
                }
            )
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_bytes = 0
    for entry in entries:
        entry_bytes = _entry_bytes(entry)
        if current and (len(current) >= max_files or current_bytes + entry_bytes > max_bytes):
            groups.append(current)
            current = []
            current_bytes = 0
        current.append(entry)
        current_bytes += entry_bytes
    if current:
        groups.append(current)

    def group_message(index: int) -> str:
        if len(groups) == 1:
            return message
        headline, separator, body = message.strip().partition("\n")
        suffixed = f"{headline} ({index + 1}/{len(groups)})"
        return suffixed + (separator + body if separator else "")

    plan = [
        {
            "index": index + 1,
            "file_count": len(group),
            "paths": [entry["path"] for entry in group],
            "deletions": [entry["path"] for entry in group if entry.get("action") == "delete"],
            "estimated_bytes": sum(_entry_bytes(entry) for entry in group),
            "message": group_message(index),
        }
        for index, group in enumerate(groups)
    ]
    return plan, blockers


def _globbed(pattern: str, path: str) -> bool:
    """Match repository paths against simple glob policy patterns."""
    import fnmatch

    return fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, pattern.removeprefix("**/"))


def _path_entries(
    *,
    files: list[FileChange],
    deletions: list[str],
    paths: list[str],
    patch_files: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize all requested file effects into secret-free plan entries."""
    entries: list[dict[str, Any]] = []
    for change in files:
        path = _clean_path(change.path, allow_empty=False)
        entries.append({"path": path, "action": "write", "bytes": len(change.content.encode("utf-8"))})
    for raw in deletions:
        entries.append({"path": _clean_path(raw, allow_empty=False), "action": "delete", "bytes": 0})
    for path_value in paths:
        path = _clean_path(path_value, allow_empty=False)
        if not any(entry["path"] == path for entry in entries):
            entries.append({"path": path, "action": "write", "bytes": 0})
    for item in patch_files:
        path = item.get("new_path") or item.get("old_path")
        if path:
            patch_output_bytes = sum(
                len(text.encode("utf-8"))
                for hunk in item.get("hunks", [])
                for operation, text in hunk.get("ops", [])
                if operation != "-"
            )
            entries.append(
                {
                    "path": path,
                    "action": "delete" if item.get("new_path") is None else "write",
                    "bytes": 0 if item.get("new_path") is None else patch_output_bytes,
                    "patch_item": item,
                }
            )
    deduped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        deduped[entry["path"]] = entry
    return list(deduped.values())


def _analyze_paths(
    entries: list[dict[str, Any]],
    *,
    repository_policy: RepositoryPolicy,
    confirm_protected: bool,
    confirm_dangerous: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Evaluate write-path fences and protected-path confirmation requirements."""
    settings = get_settings()
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    required: dict[str, dict[str, Any]] = {}
    protected_paths: list[str] = []
    configured_patterns = set(settings.protected_write_globs()) | set(repository_policy.protected_patterns)

    for entry in entries:
        path = entry["path"]
        path_prefixes = settings.path_prefixes()
        if path_prefixes and not any(path.startswith(prefix) for prefix in path_prefixes):
            blockers.append(
                {
                    "code": "path_outside_mcp_allowlist",
                    "message": f"'{path}' is outside GH_PROJECT_WRITE_PATH_PREFIXES.",
                    "remediation": "Move the change inside an allowed prefix or update the MCP write-path configuration and reload it.",
                    "path": path,
                    "config_key": "GH_PROJECT_WRITE_PATH_PREFIXES",
                    "effective_value": list(path_prefixes),
                    "requires_reload": True,
                }
            )
            continue

        workflow = path.startswith(".github/workflows/")
        github_path = path == ".github" or path.startswith(".github/")
        explicitly_allowed = path in (*settings.github_workflow_paths(), *settings.github_config_paths())
        if github_path and not explicitly_allowed:
            if workflow and settings.allow_workflow_write_with_confirmation:
                warnings.append(
                    {
                        "code": "workflow_write_enabled_by_confirmation_policy",
                        "message": f"'{path}' is not exactly allowlisted but dangerous workflow writes are explicitly enabled.",
                        "path": path,
                    }
                )
            else:
                blockers.append(
                    {
                        "code": "protected_github_path_denied",
                        "message": f"'{path}' is under .github and is not exactly allowlisted.",
                        "remediation": (
                            "Allow the exact path in GH_PROJECT_ALLOWED_GITHUB_WORKFLOW_PATHS or "
                            "GH_PROJECT_ALLOWED_GITHUB_CONFIG_PATHS, or explicitly enable "
                            "GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION for workflow files."
                        ),
                        "path": path,
                        "config_key": "GH_PROJECT_ALLOWED_GITHUB_WORKFLOW_PATHS" if workflow else "GH_PROJECT_ALLOWED_GITHUB_CONFIG_PATHS",
                        "requires_reload": True,
                    }
                )
                continue

        matched = sorted(pattern for pattern in configured_patterns if _globbed(pattern, path))
        if matched:
            protected_paths.append(path)
            required["protected_paths"] = {
                "kind": "protected_paths",
                "satisfied": confirm_protected or not settings.require_protected_write_confirmation,
                "paths": sorted(set(protected_paths)),
                "message": "Protected paths require confirm_protected=true.",
            }
            required["dangerous_write"] = {
                "kind": "dangerous_write",
                "satisfied": confirm_dangerous and settings.access_level in {"dangerous_write", "full"},
                "paths": sorted(set(protected_paths)),
                "patterns": matched,
                "message": "Dangerous protected writes require MCP_ACCESS_LEVEL=full/dangerous_write and confirm_dangerous=true.",
            }
        elif workflow and settings.require_protected_write_confirmation:
            # Even when an operator removed the default glob, workflow writes are
            # security-sensitive and remain confirmation-gated.
            protected_paths.append(path)
            required["protected_paths"] = {
                "kind": "protected_paths",
                "satisfied": confirm_protected,
                "paths": sorted(set(protected_paths)),
                "message": "Workflow writes require confirm_protected=true.",
            }
            required["dangerous_write"] = {
                "kind": "dangerous_write",
                "satisfied": confirm_dangerous and settings.access_level in {"dangerous_write", "full"},
                "paths": sorted(set(protected_paths)),
                "patterns": [".github/workflows/**"],
                "message": "Workflow writes require dangerous-write access and confirm_dangerous=true.",
            }

    for requirement in required.values():
        if not requirement["satisfied"]:
            blockers.append(
                {
                    "code": "confirmation_required" if requirement["kind"] == "protected_paths" else "dangerous_write_required",
                    "message": requirement["message"],
                    "remediation": "Re-run validation/publication with the explicit confirmation flags after reviewing the protected paths.",
                    "paths": requirement["paths"],
                    "config_key": "MCP_ACCESS_LEVEL" if requirement["kind"] == "dangerous_write" else None,
                    "requires_restart": requirement["kind"] == "dangerous_write" and settings.access_level not in {"dangerous_write", "full"},
                }
            )
    return blockers, warnings, sorted(set(protected_paths))


class ValidatePublishPlanInput(BaseModel):
    """Input schema for validate_publish_plan."""

    owner: str | None = Field(default=None, description="Repository owner. Defaults to GH_PROJECT_ORG_NAME (scope-lock checked).")
    repo: str | None = Field(default=None, description="Repository name. Defaults to GH_PROJECT_REPO_NAME (scope-lock checked).")
    base_branch: str = Field(default="", max_length=200, description="Base branch; empty resolves the repository default branch.")
    branch: str = Field(min_length=1, max_length=200, description="Proposed publication branch.")
    operation_type: str = Field(default="commit_patch", pattern=r"^(branch|commit_files|commit_patch|pull_request)$", description="Type of publication being planned.")
    paths: list[str] = Field(default_factory=list, max_length=MAX_PUBLISH_PATHS, description="Paths expected to change when full contents are not supplied.")
    files: list[FileChange] = Field(default_factory=list, max_length=MAX_PUBLISH_PATHS, description="Optional full-file changes used for size and overwrite analysis.")
    deletions: list[str] = Field(default_factory=list, max_length=MAX_PUBLISH_PATHS, description="Paths expected to be deleted.")
    patch: str = Field(default="", max_length=1_000_000, description="Optional unified diff whose paths and hunks should be validated.")
    message: str = Field(default="", max_length=2_000, description="Commit message headline/body for convention validation.")
    operation_id: str = Field(default="", max_length=121, description="Optional idempotency key planned for the publication.")
    includes_workflows: bool = Field(default=False, description="Caller-declared hint that the plan touches workflows; actual paths are always inspected independently.")
    confirm_protected: bool = Field(default=False, description="Whether the caller explicitly confirms protected paths.")
    confirm_dangerous: bool = Field(default=False, description="Whether the caller explicitly confirms dangerous protected writes.")
    overwrite_acknowledged: bool = Field(default=False, description="Whether full-file overwrite risk has been reviewed and accepted.")
    expected_base_sha: str = Field(default="", max_length=40, description="Optional expected base/branch head SHA used to detect stale publication context.")
    max_files_per_commit: int | None = Field(default=None, ge=1, le=MAX_PUBLISH_PATHS, description="Optional per-call commit grouping limit; repository/server minima still apply.")

    @field_validator("branch", "base_branch")
    @classmethod
    def _branch_chars(cls, value: str) -> str:
        if value and (not _BRANCH_RE.fullmatch(value) or ".." in value or "//" in value or value.endswith(("/", ".lock"))):
            raise ValueError("branch names must be safe git ref names")
        return value.strip()


async def validate_publish_plan(params: ValidatePublishPlanInput) -> dict:
    """Validate a proposed publication before any branch, commit, or PR write.

    The response is designed for autonomous agents: ``can_publish`` is false
    whenever a blocker exists; every blocker carries a stable code and exact
    remediation. Warnings are non-blocking states such as branch reuse or a
    behind/diverged branch. No file content, patch content, or secret is returned.
    """
    try:
        await get_service_factory().ensure_auth()
        settings = get_settings()
        repo = resolve_repository(params.owner, params.repo)
        blockers: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []

        default_branch = await _default_branch(repo)
        base_branch = params.base_branch or default_branch
        branch_reason = _check_branch(params.branch, default_branch)
        if branch_reason:
            blockers.append(
                {
                    "code": (
                        "branch_rejected_by_mcp_allowlist"
                        if settings.branch_prefixes()
                        else "invalid_branch_name"
                    ),
                    "message": branch_reason,
                    "remediation": (
                        "Choose a branch below an allowed prefix or update GH_PROJECT_WRITE_BRANCH_PREFIXES and run reload_config."
                        if settings.branch_prefixes()
                        else "Use a syntactically valid branch name."
                    ),
                    "config_key": "GH_PROJECT_WRITE_BRANCH_PREFIXES" if settings.branch_prefixes() else None,
                    "effective_value": list(settings.branch_prefixes()) or params.branch,
                    "requires_reload": bool(settings.branch_prefixes()),
                }
            )

        base_head = await _branch_head(repo, base_branch)
        if not base_head:
            blockers.append(
                {
                    "code": "base_branch_not_found",
                    "message": f"Base branch '{base_branch}' was not found in {repo}.",
                    "remediation": "Verify base_branch or use the repository default branch.",
                }
            )
        elif params.expected_base_sha and params.expected_base_sha != base_head:
            blockers.append(
                {
                    "code": "base_branch_head_changed",
                    "message": f"Base branch '{base_branch}' is no longer at the expected SHA.",
                    "remediation": "Refresh the workspace/diff from the current base head and regenerate the publish plan.",
                    "effective_value": base_head,
                    "expected_value": params.expected_base_sha,
                }
            )

        branch_head = await _branch_head(repo, params.branch)
        branch_exists = bool(branch_head)
        if branch_exists:
            warnings.append(
                {
                    "code": "existing_branch_reused",
                    "message": f"Branch '{params.branch}' already exists and will be reused with optimistic concurrency.",
                    "head_sha": branch_head,
                }
            )
            if base_head:
                try:
                    comparison = await _api(f"repos/{repo}/compare/{quote(base_branch, safe='')}...{quote(params.branch, safe='')}")
                    status = comparison.get("status") if isinstance(comparison, dict) else None
                    if status in {"behind", "diverged"}:
                        warnings.append(
                            {
                                "code": f"branch_{status}",
                                "message": f"Branch '{params.branch}' is {status} relative to '{base_branch}'.",
                                "remediation": "Prefer refreshing/rebasing the branch before publication when the change is unrelated to existing branch work.",
                                "ahead_by": comparison.get("ahead_by"),
                                "behind_by": comparison.get("behind_by"),
                            }
                        )
                except Exception:
                    warnings.append(
                        {
                            "code": "branch_comparison_unavailable",
                            "message": "Could not compare the publication branch with its base; overwrite review is required.",
                        }
                    )
        else:
            warnings.append(
                {
                    "code": "branch_will_be_created",
                    "message": f"Branch '{params.branch}' does not exist; publication may create it from '{base_branch}'.",
                }
            )

        open_pr = await _open_pr_for_branch(repo, params.branch) if branch_exists else None
        if open_pr:
            warnings.append(
                {
                    "code": "existing_pull_request_reused",
                    "message": f"Open PR #{open_pr.get('number')} already exists for this branch and should be reused.",
                    "url": open_pr.get("html_url"),
                    "number": open_pr.get("number"),
                }
            )

        repository_data = await _api(f"repos/{repo}")
        permissions = repository_data.get("permissions") if isinstance(repository_data, dict) else None
        if isinstance(permissions, dict) and permissions.get("push") is False:
            blockers.append(
                {
                    "code": "token_lacks_repository_write",
                    "message": "The authenticated token does not report push permission on the target repository.",
                    "remediation": "Use a token with repository contents write permission, or target a repository the user can write.",
                }
            )

        policy, policy_prefixes, policy_pattern, policy_source, inferred_conflicting = (
            await effective_branch_policy(repo, base_branch)
        )
        if policy.error:
            blockers.append(
                {
                    "code": "invalid_repository_agent_policy",
                    "message": f"{policy.source} could not be parsed: {policy.error}",
                    "remediation": "Fix the repository policy YAML before publishing.",
                }
            )
        explicit_branch_policy = bool(policy.branch_prefixes or policy.branch_pattern)
        if inferred_conflicting:
            blockers.append(
                {
                    "code": "conflicting_repository_branch_policy",
                    "message": "Repository documentation and workflow branch-name validators do not share any allowed branch prefix.",
                    "remediation": "Add an explicit .github/agent-policy.yaml or align the contributor documentation and CI branch validator before publishing.",
                    "policy_source": policy_source,
                }
            )
        elif policy_prefixes or policy_pattern:
            policy_refusal = branch_policy_rejection(params.branch, policy_prefixes, policy_pattern)
            if policy_refusal and explicit_branch_policy:
                blockers.append(
                    {
                        "code": "branch_rejected_by_repository_policy",
                        "message": f"{policy_refusal}.",
                        "remediation": "Rename the branch to satisfy the repository policy; do not weaken the MCP allowlist to bypass repository CI.",
                        "effective_value": params.branch,
                        "expected_value": list(policy_prefixes) if policy_prefixes else policy_pattern,
                        "policy_source": policy_source,
                    }
                )
            elif policy_refusal:
                blockers.append(
                    {
                        "code": "branch_rejected_by_repository_policy",
                        "message": f"{policy_refusal}.",
                        "remediation": "Rename the branch to satisfy the documented repository convention; do not create a branch CI or review automation is expected to reject.",
                        "effective_value": params.branch,
                        "expected_value": list(policy_prefixes) if policy_prefixes else policy_pattern,
                        "policy_source": policy_source,
                    }
                )
            overlap = [
                prefix
                for prefix in settings.branch_prefixes()
                if any(prefix.startswith(repo_prefix) or repo_prefix.startswith(prefix) for repo_prefix in policy_prefixes)
            ]
            if settings.branch_prefixes() and policy_prefixes and not overlap:
                warnings.append(
                    {
                        "code": "mcp_repository_policy_mismatch",
                        "message": "No MCP branch prefix overlaps the repository policy prefixes.",
                        "remediation": "Align GH_PROJECT_WRITE_BRANCH_PREFIXES with the repository policy and run reload_config.",
                        "config_key": "GH_PROJECT_WRITE_BRANCH_PREFIXES",
                        "effective_value": list(settings.branch_prefixes()),
                        "expected_value": list(policy_prefixes),
                        "requires_reload": True,
                    }
                )

        patch_files: list[dict[str, Any]] = []
        if params.patch:
            try:
                patch_files = _parse_unified_patch(params.patch, max_files=MAX_PUBLISH_PATHS)
            except ValueError as exc:
                blockers.append(
                    {
                        "code": "invalid_patch",
                        "message": str(exc),
                        "remediation": "Pass a text unified diff without binary changes, renames, malformed hunks, or duplicate paths.",
                    }
                )
        entries = _path_entries(files=params.files, deletions=params.deletions, paths=params.paths, patch_files=patch_files)
        if patch_files and (params.files or params.deletions):
            blockers.append(
                {
                    "code": "mixed_change_representations",
                    "message": "The plan mixes patch entries with full-file writes or deletions.",
                    "remediation": "Validate patch-based and full-file publication as separate operations so overwrite risk and idempotency semantics stay explicit.",
                }
            )
        if not entries:
            blockers.append(
                {
                    "code": "empty_publish_plan",
                    "message": "The plan contains no file changes.",
                    "remediation": "Provide paths, files, deletions, or a patch.",
                }
            )

        path_blockers, path_warnings, protected_paths = _analyze_paths(
            entries,
            repository_policy=policy,
            confirm_protected=params.confirm_protected,
            confirm_dangerous=params.confirm_dangerous,
        )
        blockers.extend(path_blockers)
        warnings.extend(path_warnings)
        if params.includes_workflows and not any(path.startswith(".github/workflows/") for path in protected_paths + [entry["path"] for entry in entries]):
            warnings.append(
                {
                    "code": "workflow_hint_mismatch",
                    "message": "includes_workflows=true was declared but no workflow path was detected; the detected paths are authoritative.",
                }
            )

        if params.files and not params.overwrite_acknowledged:
            blockers.append(
                {
                    "code": "full_file_overwrite_risk_unacknowledged",
                    "message": "The plan uses full file contents, which can overwrite newer remote work when generated from a stale or mixed workspace.",
                    "remediation": "Prefer patch publication, or review remote file state and set overwrite_acknowledged=true.",
                }
            )

        max_files = min(
            value
            for value in (
                settings.publish_max_files_per_commit,
                policy.max_files_per_commit,
                params.max_files_per_commit,
            )
            if value is not None
        )
        max_bytes = min(
            value
            for value in (settings.publish_max_commit_bytes, policy.max_commit_bytes)
            if value is not None
        )
        commit_plan, grouping_blockers = _build_commit_plan(
            entries,
            max_files=max_files,
            max_bytes=max_bytes,
            message=params.message or "chore: publish agent changes",
        )
        blockers.extend(grouping_blockers)
        if policy.require_conventional_commits and params.message and not _CONVENTIONAL_RE.match(params.message.strip()):
            blockers.append(
                {
                    "code": "commit_message_policy_violation",
                    "message": "The repository policy requires Conventional Commits.",
                    "remediation": "Use a message such as 'feat(scope): summary'.",
                    "policy_source": policy.source,
                }
            )

        required_confirmations = []
        if protected_paths:
            required_confirmations.extend(["protected_paths", "dangerous_write"])
        if params.files:
            required_confirmations.append("overwrite_risk")
        for item in (*blockers, *warnings):
            if item.get("config_key") and "config_path" not in item:
                item["config_path"] = str(configured_config_file())

        return ToolSuccess(
            data={
                "can_publish": not blockers,
                "repository": repo,
                "operation_type": params.operation_type,
                "operation_id": params.operation_id or None,
                "base_branch": {"name": base_branch, "head_sha": base_head, "is_default": base_branch == default_branch},
                "branch": {"name": params.branch, "exists": branch_exists, "head_sha": branch_head},
                "blockers": blockers,
                "warnings": warnings,
                "required_confirmations": sorted(set(required_confirmations)),
                "commit_plan": commit_plan,
                "commit_count": len(commit_plan),
                "file_count": len(entries),
                "protected_paths": protected_paths,
                "policy": {
                    "mcp_branch_prefixes": list(settings.branch_prefixes()),
                    "repository_branch_prefixes": list(policy_prefixes),
                    "repository_branch_pattern": policy_pattern or None,
                    "repository_policy_source": policy_source,
                    "agent_policy_present": policy.present,
                    "max_files_per_commit": max_files,
                    "max_commit_bytes": max_bytes,
                },
                "permissions": {"push": permissions.get("push") if isinstance(permissions, dict) else None},
            }
        ).model_dump()
    except ValueError as exc:
        return _structured_validation_error(
            str(exc),
            code="invalid_publish_plan_input",
            remediation="Correct branch names and repository-relative paths, then rerun validation.",
        )
    except Exception as exc:
        return handle_tool_error(exc, context="Validate publish plan failed")


class PreviewPatchInput(BaseModel):
    """Input schema for preview_patch."""

    owner: str | None = Field(default=None, description="Repository owner. Defaults to GH_PROJECT_ORG_NAME (scope-lock checked).")
    repo: str | None = Field(default=None, description="Repository name. Defaults to GH_PROJECT_REPO_NAME (scope-lock checked).")
    branch: str = Field(min_length=1, max_length=200, description="Branch against which the patch is tested.")
    patch: str = Field(min_length=1, max_length=1_000_000, description="Text unified diff to validate without writing.")
    expected_head_sha: str = Field(default="", max_length=40, description="Optional branch head SHA that must match before application.")


async def _materialize_patch(
    repo: str,
    branch: str,
    patch_files: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply parsed hunks in memory and return content hashes plus failures."""
    materialized: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for item in patch_files:
        old_path = item.get("old_path")
        new_path = item.get("new_path")
        path = new_path or old_path
        try:
            original = ""
            if old_path:
                fetched = await _fetch_raw_file(repo, old_path, branch)
                if fetched is None:
                    raise ValueError(f"source file '{old_path}' does not exist on '{branch}'")
                original = fetched
            updated = _apply_hunks(original, item["hunks"])
            entry = {
                "path": path,
                "action": "delete" if new_path is None else "write",
                "sha256": "" if new_path is None else _sha256_text(updated),
                "bytes": 0 if new_path is None else len(updated.encode("utf-8")),
                "content": "" if new_path is None else updated,
            }
            materialized.append(entry)
        except ValueError as exc:
            failures.append({"path": path, "code": "patch_does_not_apply", "message": str(exc)})
    return materialized, failures


async def preview_patch(params: PreviewPatchInput) -> dict:
    """Check whether a unified diff applies cleanly without writing anything.

    Returns per-file outcomes and output hashes only; patch and file contents
    are never echoed back. A false ``applies_cleanly`` is a valid inspection
    result, not an opaque tool failure.
    """
    try:
        await get_service_factory().ensure_auth()
        repo = resolve_repository(params.owner, params.repo)
        branch_head = await _branch_head(repo, params.branch)
        if not branch_head:
            return _structured_validation_error(
                f"Branch '{params.branch}' was not found.",
                code="branch_not_found",
                remediation="Create the branch first or preview against an existing branch.",
            )
        if params.expected_head_sha and params.expected_head_sha != branch_head:
            return ToolSuccess(
                data={
                    "applies_cleanly": False,
                    "repository": repo,
                    "branch": params.branch,
                    "branch_head_sha": branch_head,
                    "expected_head_sha": params.expected_head_sha,
                    "files": [],
                    "errors": [
                        {
                            "code": "branch_head_changed",
                            "message": "The branch head differs from expected_head_sha; refresh the patch before previewing.",
                        }
                    ],
                }
            ).model_dump()
        try:
            patch_files = _parse_unified_patch(params.patch, max_files=MAX_PUBLISH_PATHS)
        except ValueError as exc:
            return ToolSuccess(
                data={
                    "applies_cleanly": False,
                    "repository": repo,
                    "branch": params.branch,
                    "branch_head_sha": branch_head,
                    "files": [],
                    "errors": [{"code": "invalid_patch", "message": str(exc)}],
                }
            ).model_dump()
        materialized, failures = await _materialize_patch(repo, params.branch, patch_files)
        return ToolSuccess(
            data={
                "applies_cleanly": not failures,
                "repository": repo,
                "branch": params.branch,
                "branch_head_sha": branch_head,
                "patch_sha256": _sha256_text(params.patch),
                "files": [
                    {key: value for key, value in entry.items() if key != "content"}
                    for entry in materialized
                ],
                "errors": failures,
                "content_note": "Contents are intentionally omitted; hashes are provided for verification.",
            }
        ).model_dump()
    except Exception as exc:
        return handle_tool_error(exc, context="Preview patch failed")


class CommitPatchInput(BaseModel):
    """Input schema for commit_patch."""

    owner: str | None = Field(default=None, description="Repository owner. Defaults to GH_PROJECT_ORG_NAME (scope-lock checked).")
    repo: str | None = Field(default=None, description="Repository name. Defaults to GH_PROJECT_REPO_NAME (scope-lock checked).")
    branch: str = Field(min_length=1, max_length=200, description="Publication branch with an allowed prefix.")
    base_branch: str = Field(default="", max_length=200, description="Base branch used when create_branch_if_missing=true; empty = repository default.")
    message: str = Field(min_length=1, max_length=2_000, description="Commit message headline (Conventional Commits recommended), optional body after a blank line.")
    patch: str = Field(min_length=1, max_length=1_000_000, description="Text unified diff to apply.")
    expected_head_sha: str = Field(min_length=40, max_length=40, description="Branch/base head SHA the first commit must build on.")
    operation_id: str = Field(default="", max_length=121, description="Optional stable idempotency key; empty derives one from request metadata and patch hash.")
    create_branch_if_missing: bool = Field(default=False, description="Create the branch from base_branch when absent.")
    confirm_protected: bool = Field(default=False, description="Required true when protected paths are present.")
    confirm_dangerous: bool = Field(default=False, description="Required true with dangerous_write access when dangerous protected paths are present.")
    max_files_per_commit: int | None = Field(default=None, ge=1, le=MAX_PUBLISH_PATHS, description="Optional lower grouping limit for this operation.")


async def _commit_materialized_group(
    repo: str,
    branch: str,
    message: str,
    entries: list[dict[str, Any]],
    expected_head: str,
) -> dict[str, Any]:
    """Create one atomic commit for already materialized file contents."""
    additions = []
    deletions = []
    for entry in entries:
        if entry["action"] == "delete":
            deletions.append({"path": entry["path"]})
        else:
            additions.append(
                {
                    "path": entry["path"],
                    "contents": base64.b64encode(entry["content"].encode("utf-8")).decode("ascii"),
                }
            )
    headline, _, body = message.strip().partition("\n")
    commit_message: dict[str, str] = {"headline": headline.strip()[:250]}
    if body.strip():
        commit_message["body"] = body.strip()
    variables = {
        "input": {
            "branch": {"repositoryNameWithOwner": repo, "branchName": branch},
            "message": commit_message,
            "expectedHeadOid": expected_head,
            "fileChanges": {"additions": additions, "deletions": deletions},
        }
    }
    executor = await get_service_factory().graphql()
    response = await executor.execute_with_retry(_CREATE_COMMIT, variables, is_mutation=True)
    data = response.get("data", response) if isinstance(response, dict) else {}
    commit = ((data or {}).get("createCommitOnBranch") or {}).get("commit") or {}
    if not commit.get("oid"):
        raise RuntimeError("GitHub did not return the created commit")
    return commit


async def _execute_patch_operation(
    *,
    repo: str,
    params: CommitPatchInput,
    operation_id: str,
    request_fingerprint: str,
    store: PublishOperationStore,
    skip_paths: frozenset[str] | None = None,
) -> dict:
    """Execute a validated patch operation and persist recovery metadata."""
    base_branch = params.base_branch or await _default_branch(repo)

    # Validate every branch/path/repository-policy constraint before any write.
    # In particular, branch creation is itself a mutation and must never be used
    # to discover whether the branch name would have been rejected.
    patch_files = _parse_unified_patch(params.patch, max_files=MAX_PUBLISH_PATHS)
    if skip_paths:
        patch_files = [
            item
            for item in patch_files
            if (item.get("new_path") or item.get("old_path")) not in skip_paths
        ]
    if not patch_files:
        return _structured_validation_error(
            "No unverified patch files remain for this operation.",
            code="nothing_to_resume",
            remediation="Run recover_publish_operation without resume; the operation may already be complete.",
            details={"operation_id": operation_id},
        )

    validation = await validate_publish_plan(
        ValidatePublishPlanInput(
            owner=repo.split("/", 1)[0],
            repo=repo.split("/", 1)[1],
            base_branch=base_branch,
            branch=params.branch,
            operation_type="commit_patch",
            paths=[] if not skip_paths else [item.get("new_path") or item.get("old_path") for item in patch_files],
            patch="" if skip_paths else params.patch,
            message=params.message,
            operation_id=operation_id,
            confirm_protected=params.confirm_protected,
            confirm_dangerous=params.confirm_dangerous,
            expected_base_sha="",
            max_files_per_commit=params.max_files_per_commit,
        )
    )
    if not validation.get("ok"):
        return validation
    plan_data = validation["data"]
    if not plan_data["can_publish"]:
        return _structured_validation_error(
            "Publish validation failed; no write was attempted.",
            code="publish_validation_failed",
            remediation="Resolve every blocker or supply the required explicit confirmations, then retry with the same operation_id.",
            details={"operation_id": operation_id, "blockers": plan_data["blockers"], "warnings": plan_data["warnings"]},
        )

    branch_head = await _branch_head(repo, params.branch)
    if not branch_head:
        if not params.create_branch_if_missing:
            return _structured_validation_error(
                f"Branch '{params.branch}' was not found.",
                code="branch_not_found",
                remediation="Create it first or set create_branch_if_missing=true after validating the publish plan.",
                details={"operation_id": operation_id},
            )
        base_head = await _branch_head(repo, base_branch)
        if not base_head:
            return _structured_validation_error(
                f"Base branch '{base_branch}' was not found.",
                code="base_branch_not_found",
                remediation="Choose an existing base branch.",
                details={"operation_id": operation_id},
            )
        try:
            await get_service_factory().gh().run(
                [
                    "api",
                    "--method",
                    "POST",
                    f"repos/{repo}/git/refs",
                    "-f",
                    f"ref=refs/heads/{params.branch}",
                    "-f",
                    f"sha={base_head}",
                ]
            )
            branch_head = base_head
        except Exception as exc:  # noqa: BLE001 - reconcile a create/exists race explicitly
            branch_head = await _branch_head(repo, params.branch)
            if not branch_head:
                raise RuntimeError(f"branch creation result is unknown and the branch is absent: {exc}") from exc
    if branch_head != params.expected_head_sha:
        return _structured_validation_error(
            "Branch head differs from expected_head_sha.",
            code="branch_head_changed",
            remediation="Refresh the patch and call again with the current head SHA; do not retry blindly.",
            details={"operation_id": operation_id, "effective_value": branch_head},
            effective_value=branch_head,
            expected_value=params.expected_head_sha,
        )

    materialized, failures = await _materialize_patch(repo, params.branch, patch_files)
    if failures:
        return _structured_validation_error(
            "Patch does not apply cleanly to the target branch.",
            code="patch_does_not_apply",
            remediation="Run preview_patch, refresh the diff, and retry with a clean patch.",
            details={"operation_id": operation_id, "errors": failures},
        )

    entries_by_path = {entry["path"]: entry for entry in materialized}
    # Validation can only estimate patch payload sizes. Execution has the exact
    # materialized file bytes, so rebuild the groups before writing; never let
    # an undersized estimate bypass the configured GraphQL/operator byte fence.
    exact_commit_plan, exact_grouping_blockers = _build_commit_plan(
        materialized,
        max_files=int(plan_data["policy"]["max_files_per_commit"]),
        max_bytes=int(plan_data["policy"]["max_commit_bytes"]),
        message=params.message,
    )
    if exact_grouping_blockers:
        return _structured_validation_error(
            "Publish validation failed after exact patch materialization; no write was attempted.",
            code="publish_validation_failed",
            remediation="Split or reduce the oversized file change, then validate the plan again.",
            details={"operation_id": operation_id, "blockers": exact_grouping_blockers},
        )
    plan_data["commit_plan"] = exact_commit_plan
    grouped_entries = [
        [entries_by_path[path] for path in group["paths"] if path in entries_by_path]
        for group in exact_commit_plan
    ]
    protected_paths = plan_data.get("protected_paths", [])
    prior_record = store.load(operation_id) or {}
    prior_expected_raw = prior_record.get("expected_files")
    prior_expected: dict[str, Any] = dict(prior_expected_raw) if isinstance(prior_expected_raw, dict) else {}
    expected_files = {
        **prior_expected,
        **{
            entry["path"]: {"action": entry["action"], "sha256": entry["sha256"]}
            for entry in materialized
        },
    }
    record = {
        **prior_record,
        "operation_id": operation_id,
        "status": "in_progress",
        "request_fingerprint": request_fingerprint,
        "repository": repo,
        "branch": params.branch,
        "base_branch": base_branch,
        "message_headline": params.message.splitlines()[0][:250],
        "patch_sha256": _sha256_text(params.patch),
        "commit_plan": plan_data["commit_plan"],
        "commits_completed": prior_record.get("commits_completed", []),
        "expected_files": expected_files,
        "protected_paths": sorted(set(protected_paths) | set(prior_record.get("protected_paths", []))),
    }
    store.save(record)
    audit = None
    if protected_paths:
        audit = audit_publish_event(
            operation_id=operation_id,
            action="commit_patch",
            repository=repo,
            branch=params.branch,
            paths=list(entries_by_path),
            protected_paths=protected_paths,
            confirmations=["protected_paths", "dangerous_write"],
            outcome="started",
        )

    commits: list[dict[str, Any]] = list(record.get("commits_completed", []))
    current_head = params.expected_head_sha
    try:
        for index, group in enumerate(grouped_entries):
            message = plan_data["commit_plan"][index]["message"]
            commit = await _commit_materialized_group(repo, params.branch, message, group, current_head)
            commits.append(
                {
                    "index": index + 1,
                    "commit_sha": commit.get("oid"),
                    "commit_url": commit.get("url"),
                    "paths": [entry["path"] for entry in group],
                }
            )
            current_head = str(commit.get("oid"))
            record["commits_completed"] = commits
            store.save(record)
    except Exception as exc:  # noqa: BLE001 - mutation outcome may be unknown
        record["status"] = "unknown"
        record["error"] = bounded_text(str(exc), 500)
        record["recovery"] = "Inspect remote state with recover_publish_operation before any retry."
        store.save(record)
        if protected_paths:
            audit_publish_event(
                operation_id=operation_id,
                action="commit_patch",
                repository=repo,
                branch=params.branch,
                paths=list(entries_by_path),
                protected_paths=protected_paths,
                confirmations=["protected_paths", "dangerous_write"],
                outcome="unknown",
                details={"error": bounded_text(str(exc), 200)},
            )
        return build_error_response(
            error_type="internal",
            message=f"Publish operation state is unknown after a mutation error: {exc}",
            suggestion="Do not retry blindly. Run recover_publish_operation with the same operation_id and reconcile remote state first.",
            code="publish_operation_unknown",
            remediation="Run recover_publish_operation(operation_id=...) before any retry.",
            retryable=False,
            details={"operation_id": operation_id, "commits_completed": commits},
        )

    result = {
        "operation_id": operation_id,
        "repository": repo,
        "branch": params.branch,
        "base_branch": base_branch,
        "commits": commits,
        "commit_count": len(commits),
        "head_sha": current_head,
        "idempotent_replay": False,
        "protected_paths": protected_paths,
        "audit": audit,
        "next_step": f"Open or reuse a pull request with create_pull_request(head='{params.branch}', base='{base_branch}').",
    }
    record["status"] = "completed"
    record["result"] = result
    store.save(record)
    if protected_paths:
        audit = audit_publish_event(
            operation_id=operation_id,
            action="commit_patch",
            repository=repo,
            branch=params.branch,
            paths=list(entries_by_path),
            protected_paths=protected_paths,
            confirmations=["protected_paths", "dangerous_write"],
            outcome="completed",
            details={"commit_count": len(commits)},
        )
        result["audit"] = audit
    return ToolSuccess(data=result).model_dump()


async def commit_patch(params: CommitPatchInput) -> dict:
    """Apply a unified diff as one or more optimistic-concurrency commits.

    The operation is idempotent by ``operation_id``: a completed record replays
    its original result, while an unknown/incomplete record requires explicit
    recovery. Mutations are never retried automatically when the remote state
    may be unknown.
    """
    try:
        await get_service_factory().ensure_auth()
        repo = resolve_repository(params.owner, params.repo)
        fingerprint = fingerprint_payload(
            {
                "repository": repo,
                "branch": params.branch,
                "base_branch": params.base_branch,
                "message": params.message,
                "patch_sha256": _sha256_text(params.patch),
                "expected_head_sha": params.expected_head_sha,
                "max_files_per_commit": params.max_files_per_commit,
            }
        )
        operation_id = validate_operation_id(params.operation_id) if params.operation_id else generated_operation_id(
            {"repository": repo, "branch": params.branch, "request": fingerprint}
        )
        store = PublishOperationStore()
        async with _operation_lock(operation_id):
            existing = store.load(operation_id)
            if existing and not store.compare_fingerprint(existing, fingerprint):
                return _structured_validation_error(
                    f"operation_id '{operation_id}' is already used for a different publish request.",
                    code="operation_id_conflict",
                    remediation="Choose a new operation_id or recover the original operation with its original payload.",
                    details={"operation_id": operation_id},
                )
            if existing and existing.get("status") == "completed":
                result = dict(existing.get("result") or {})
                result["idempotent_replay"] = True
                result["operation_id"] = operation_id
                return ToolSuccess(data=result).model_dump()
            if existing and existing.get("status") in {"in_progress", "unknown", "recovery_approved"}:
                return _structured_validation_error(
                    f"Publish operation '{operation_id}' is {existing.get('status')} and must be reconciled before retrying.",
                    code="publish_operation_requires_recovery",
                    remediation="Run recover_publish_operation with the same operation_id before attempting any write.",
                    details={"operation_id": operation_id, "status": existing.get("status"), "commits_completed": existing.get("commits_completed", [])},
                )
            return await _execute_patch_operation(
                repo=repo,
                params=params,
                operation_id=operation_id,
                request_fingerprint=fingerprint,
                store=store,
            )
    except ValueError as exc:
        return _structured_validation_error(
            str(exc),
            code="invalid_patch_or_operation_input",
            remediation="Pass a valid operation_id and a text unified diff without binary/rename entries.",
        )
    except Exception as exc:
        return handle_tool_error(exc, context="Commit patch failed")


class RecoverPublishOperationInput(BaseModel):
    """Input schema for recover_publish_operation."""

    owner: str | None = Field(default=None, description="Repository owner. Defaults to GH_PROJECT_ORG_NAME (scope-lock checked).")
    repo: str | None = Field(default=None, description="Repository name. Defaults to GH_PROJECT_REPO_NAME (scope-lock checked).")
    operation_id: str = Field(min_length=3, max_length=121, description="Operation id returned by commit_patch.")
    patch: str = Field(default="", max_length=1_000_000, description="Original patch, required only when resume=true.")
    resume: bool = Field(default=False, description="Attempt to finish the operation after reconciliation.")
    confirm_protected: bool = Field(default=False, description="Required when resuming protected paths.")
    confirm_dangerous: bool = Field(default=False, description="Required when resuming dangerous protected writes.")


async def recover_publish_operation(params: RecoverPublishOperationInput) -> dict:
    """Reconcile an incomplete publish operation before any retry or resume.

    Recovery verifies final content hashes and deletion state on GitHub. It does
    not infer success from process state alone. When the operation is incomplete,
    the response names the exact missing/mismatched paths and whether supplying
    the original patch with ``resume=true`` can continue safely.
    """
    try:
        await get_service_factory().ensure_auth()
        repo = resolve_repository(params.owner, params.repo)
        operation_id = validate_operation_id(params.operation_id)
        store = PublishOperationStore()
        record = store.load(operation_id)
        if record is None:
            return build_error_response(
                error_type="not_found",
                message=f"No publish operation record exists for '{operation_id}'.",
                suggestion="Verify the operation_id. If the process/container state was lost, inspect the branch and PR directly before retrying.",
                code="publish_operation_not_found",
                remediation="Re-run validate_publish_plan and use a fresh operation_id only after confirming remote state.",
            )
        if record.get("repository") != repo:
            return _structured_validation_error(
                "The operation belongs to a different repository.",
                code="publish_operation_repository_mismatch",
                remediation="Call recovery with the repository used by the original operation or omit owner/repo inside the locked scope.",
                details={"operation_id": operation_id, "operation_repository": record.get("repository")},
            )

        expected_files = record.get("expected_files") if isinstance(record.get("expected_files"), dict) else {}
        mismatches: list[dict[str, Any]] = []
        verified: list[str] = []
        branch = str(record.get("branch"))
        branch_head = await _branch_head(repo, branch)
        branch_missing = branch_head is None
        if not branch_missing:
            for path, expectation in sorted(expected_files.items()):
                current = await _fetch_raw_file(repo, path, branch)
                if expectation.get("action") == "delete":
                    if current is None:
                        verified.append(path)
                    else:
                        mismatches.append({"path": path, "code": "deletion_not_applied"})
                elif current is not None and _sha256_text(current) == expectation.get("sha256"):
                    verified.append(path)
                else:
                    mismatches.append(
                        {
                            "path": path,
                            "code": "content_missing_or_mismatch" if current is not None else "file_missing",
                        }
                    )
        complete = bool(expected_files) and not mismatches and not branch_missing
        if complete:
            record["status"] = "completed"
            store.save(record)
        status = "completed" if complete else str(record.get("status", "unknown"))
        data = {
            "operation_id": operation_id,
            "repository": repo,
            "branch": branch,
            "branch_exists": not branch_missing,
            "status": status,
            "branch_head_sha": branch_head,
            "verified_paths": verified,
            "mismatches": mismatches,
            "commits_completed": record.get("commits_completed", []),
            "can_resume": bool(mismatches) and not branch_missing,
            "resume_instructions": (
                "The recorded branch is missing; inspect repository history and reconcile manually before starting a fresh operation."
                if branch_missing
                else "Supply the original patch with resume=true and the required confirmations."
                if mismatches
                else "No resume needed; remote state matches the recorded final content hashes."
            ),
        }
        if not params.resume:
            return ToolSuccess(data=data).model_dump()
        if complete:
            return ToolSuccess(data={**data, "resumed": False, "message": "Operation is already complete; no write was needed."}).model_dump()
        if branch_missing:
            return _structured_validation_error(
                "The recorded publish branch is missing; automatic resume is unsafe.",
                code="publish_branch_missing",
                remediation="Inspect repository history and remote state manually, then start a fresh validated operation if the change is still needed.",
                details={"operation_id": operation_id, "branch": branch},
            )
        if not params.patch:
            return _structured_validation_error(
                "resume=true requires the original patch.",
                code="recovery_patch_required",
                remediation="Pass the exact original patch so its fingerprint can be verified before resuming.",
                details={"operation_id": operation_id},
            )
        if _sha256_text(params.patch) != record.get("patch_sha256"):
            return _structured_validation_error(
                "The supplied patch does not match the original operation fingerprint.",
                code="recovery_patch_mismatch",
                remediation="Do not improvise a different patch. Reconcile manually or start a fresh validated operation.",
                details={"operation_id": operation_id},
            )
        resume_params = CommitPatchInput(
            owner=repo.split("/", 1)[0],
            repo=repo.split("/", 1)[1],
            branch=branch,
            base_branch=str(record.get("base_branch") or ""),
            message=str(record.get("message_headline") or "chore: resume publish operation"),
            patch=params.patch,
            expected_head_sha=branch_head or "",
            operation_id=operation_id,
            create_branch_if_missing=False,
            confirm_protected=params.confirm_protected,
            confirm_dangerous=params.confirm_dangerous,
        )
        # Mark recovery as operator-approved before calling the execution path;
        # the idempotency record itself prevents blind duplicate retries.
        async with _operation_lock(operation_id):
            record["status"] = "recovery_approved"
            store.save(record)
            return await _execute_patch_operation(
                repo=repo,
                params=resume_params,
                operation_id=operation_id,
                request_fingerprint=str(record.get("request_fingerprint")),
                store=store,
                skip_paths=frozenset(verified),
            )
    except ValueError as exc:
        return _structured_validation_error(
            str(exc),
            code="invalid_recovery_input",
            remediation="Pass the exact operation_id returned by commit_patch.",
        )
    except Exception as exc:
        return handle_tool_error(exc, context="Recover publish operation failed")


PUBLISHING_TOOLS: list[Any] = [
    validate_publish_plan,
    preview_patch,
    commit_patch,
    recover_publish_operation,
]

__all__ = ["PUBLISHING_TOOLS", *(fn.__name__ for fn in PUBLISHING_TOOLS)]
