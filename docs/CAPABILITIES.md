# MCP Tool Capabilities Matrix

This document defines the minimum permissions required for each MCP tool,
organized by capability domain. Use this to configure least-privilege tokens.

## Access levels & scope lock

Two server-enforced switches sit ABOVE the per-tool capability model below.
They narrow what a client can do regardless of what the token allows.

### `MCP_ACCESS_LEVEL` — which tools are registered

| Level | Registered tools | Permanent-delete tools |
|-------|------------------|------------------------|
| `read` | read-only tools only | not registered |
| `write` *(default)* | read + write (create/update/close/archive/move) | not registered |
| `full` | every tool | registered, each requires `confirm:true` |

A tool hidden at the active level is **not registered** — the client cannot see
or call it (`server_info.tool_exposure` reports how many are hidden, including
`hidden_delete_tools`). The variable is **`MCP_`-prefixed** (not `GH_PROJECT_`),
matching the write-policy variable convention in `mcp-monday-projects`.

`MCP_ACCESS_LEVEL=dangerous_write` is a least-privilege level for protected
publishing and dangerous operations. Its tool registry remains the write-level
surface: it does **not** expose permanent-delete tools. Those remain exclusive
to the backwards-compatible `full` level and still require their own
`confirm=true`. Use `write` for normal publication and reserve the dangerous
level for trusted operators.
Protected workflow/config publishing additionally requires configuration opt-in
plus explicit `confirm_protected` and `confirm_dangerous` per operation.

The five permanent-delete tools (`delete_project_item`, `delete_issue`,
`delete_issue_comment`, `delete_label`, `delete_milestone`) are the only tools
classified *delete*. They appear ONLY at `full`, and each refuses unless called
with `confirm:true`, naming the reversible alternative in its refusal.

### `MCP_TOOL_PROFILE` — role-shaped catalog exposure

`MCP_TOOL_PROFILE` narrows the registered tools by role after the access level
has been applied. It is a visibility/ergonomics control and a least-privilege
boundary for tool selection, but it never expands the write/delete boundary.

| Profile | Capability emphasis |
|---------|---------------------|
| `full` | every capability allowed by `MCP_ACCESS_LEVEL` |
| `developer` | issues, pull requests, repository content, project-board updates, Actions read |
| `devops` | developer surface plus workflow/deployment/release automation and controlled merges |
| `project_manager` | Projects V2, planning, milestones, labels, reporting and non-destructive issue writes |
| `read_only` | read capabilities only |
| `commenter` | issue read plus comment write |

Use it together with, not instead of, the token's GitHub permissions:
`MCP_ACCESS_LEVEL=write MCP_TOOL_PROFILE=project_manager` gives a PM-shaped
mutation surface without permanent deletes.

### `GH_PROJECT_SCOPE_LOCK` — target confinement

| Value | Effect |
|-------|--------|
| `false` *(default)* | The server is as wide as the token allows. |
| `true` | Every tool is confined to the configured `GH_PROJECT_ORG_NAME` / `GH_PROJECT_REPO_NAME` / `GH_PROJECT_PROJECT_NUMBER`. A call naming any other owner/repo/project is refused with a typed error naming `GH_PROJECT_SCOPE_LOCK`, before any mutation. Creating repositories / new projects is disabled while the lock is on. |

This is the parity concept with `mcp-monday-projects`' `MONDAY_WORKSPACE_ID`.
`server_info` reports both the level and the scope lock at runtime.

### Recommended presets

| Profile | `MCP_ACCESS_LEVEL` | `GH_PROJECT_SCOPE_LOCK` |
|---------|--------------------|-------------------------|
| Analyst / reporting | `read` | `true` |
| Day-to-day automation | `write` | `true` |
| Maintenance (incl. deletes) | `full` | `false` |

---

## Capability Definitions

| Capability | Description |
|------------|-------------|
| `issues.read` | Read issue titles, bodies, labels, assignees, milestones |
| `issues.write` | Create, edit, close, reopen issues; manage sub-issues |
| `comments.read` | Read issue/PR comments |
| `comments.write` | Create, edit, delete issue/PR comments |
| `projects.read` | Read project board items, fields, statuses |
| `projects.write` | Create/update/archive project items; modify field values |
| `planning.read` | Read sprint/milestone data for reports and summaries |
| `planning.write` | Create milestones, manage sprints, modify planning artifacts |
| `labels.read` | List repository labels |
| `labels.write` | Create and modify repository labels |
| `pull_requests.read` | Read PR details, linked issues, merge status |
| `pull_requests.write` | Create/update PRs, link PRs, merge ready PRs, close linked issues |
| `actions.read` | List workflows, runs, artifacts, environments and deployments; read check runs, commit statuses and job logs |
| `actions.write` | Re-run/cancel workflow runs, dispatch `workflow_dispatch` workflows, create deployments, and create repository Actions placeholders |
| `repositories.write` | Create repositories for a user or organization |
| `server.read` | Inspect server capabilities, effective redacted runtime configuration, and diagnostics |
| `server.write` | Hot-reload safe runtime configuration keys (never transport/auth/registry secrets) |

---

## Token Scope Mapping

### Classic Personal Access Token (PAT)

| Capability | Required Scope |
|------------|---------------|
| `issues.read` | `repo` |
| `issues.write` | `repo` |
| `comments.read` | `repo` |
| `comments.write` | `repo` |
| `projects.read` | `read:project` |
| `projects.write` | `project` |
| `planning.read` | `repo` |
| `planning.write` | `repo` |
| `labels.read` | `repo` |
| `labels.write` | `repo` |
| `pull_requests.read` | `repo` |
| `pull_requests.write` | `repo` |
| `actions.read` | `repo` |
| `actions.write` | `repo`, `workflow` |
| `contents.read` | `repo` |
| `contents.write` | `repo` |

**Minimum classic PAT for full MCP access:** `repo`, `project`, `read:org`

### Fine-Grained Personal Access Token

| Capability | Repository Permission | Organization Permission |
|------------|----------------------|------------------------|
| `issues.read` | Issues: Read | — |
| `issues.write` | Issues: Read and write | — |
| `comments.read` | Issues: Read | — |
| `comments.write` | Issues: Read and write | — |
| `projects.read` | — | Projects: Read |
| `projects.write` | — | Projects: Read and write |
| `planning.read` | Issues: Read | — |
| `planning.write` | Issues: Read and write | — |
| `labels.read` | Issues: Read | — |
| `labels.write` | Issues: Read and write | — |
| `pull_requests.read` | Pull requests: Read | — |
| `pull_requests.write` | Pull requests: Read and write | — |
| `actions.read` | Actions: Read, Checks: Read, Commit statuses: Read, Pull requests: Read, Deployments: Read | — |
| `actions.write` | Actions: Read and write, Deployments: Read and write | — |
| `contents.read` | Contents: Read | — |
| `contents.write` | Contents: Read and write | — |

Fine-grained PAT permission note: the `actions.write` configuration tools use
resource-specific repository permissions rather than the broad Actions permission:

- `ensure_repository_action_secret_placeholder` requires repository **Secrets: Read and write**.
- `ensure_repository_action_variable` requires repository **Variables: Read and write**.

`Actions: Read and write` by itself is not sufficient for those two tools.

---

## Example Profiles

### Read-Only Analyst

- Classic: `repo` (read), `read:project`
- Fine-Grained: Issues(Read), Pull requests(Read), Org Projects(Read)
- Capabilities: `issues.read`, `comments.read`, `projects.read`, `planning.read`, `labels.read`, `pull_requests.read`

### Project Manager (full)

- Classic: `repo`, `project`, `read:org`
- Fine-Grained: Issues(Read+Write), Pull requests(Read+Write), Org Projects(Read+Write)
- Capabilities: All

### Issue Commenter

- Classic: `repo`
- Fine-Grained: Issues(Read+Write)
- Capabilities: `issues.read`, `comments.read`, `comments.write`

---

## Tool × Capability Matrix

The per-tool list (access tier and required capabilities for all tools) is
generated from `core/capabilities.py` into [TOOLS.md](TOOLS.md), and CI fails
when it drifts (`tests/test_tool_docs.py`). It is not repeated here, so it
cannot go stale. Two classification rules worth knowing:

- A tool is **write** when it needs any `*.write` capability, **read**
  otherwise; permanent deletes are a separate **delete** tier (`full` only).
- Dry-run-first executable helpers (`project_bulk_*_by_filter` and
  `project_import_markdown`) default to a non-mutating plan but can apply
  changes only when `dry_run=false` and `confirm=true`; because execution is
  possible, they are **write** tools. Truly plan-only helpers such as
  `project_set_default_*`, `project_sync_issue_metadata`, and
  `auto_triage_issue` remain read-only.

### Board structure (Status columns and views)

The public Project V2 API now supports editing single-select options
(`updateProjectV2Field.singleSelectOptions`) and creating/updating views
(`createProjectV2View`, `updateProjectV2View`) — verified by schema
introspection on 2026-09-27. The server exposes them as:

| Tool | Access | Safety |
|------|--------|--------|
| `set_field_options` | write | `dry_run: true` by default; existing options are sent back with their id (items keep their value, even on rename); unlisted options are **kept** unless `remove_missing: true`, which additionally requires `confirm: true` because items holding a removed option lose it. |
| `list_project_views` | read | — |
| `create_project_view` | write | Creates a board/table/roadmap view, optionally with a filter. Views have no delete tool here. |

Native workflows (built-in automations) can be inspected with
`list_project_workflows`. GitHub exposes no public mutation to create, edit,
enable, or disable their rules. The only lifecycle mutation is
`deleteProjectV2Workflow`; because a deleted workflow cannot be recreated
through the API, `delete_project_workflow` is a permanent-delete tool exposed
only at `MCP_ACCESS_LEVEL=full` and requires `confirm=true`. For executable
automation, prefer the deterministic MCP workflows (`complete_issue`,
`triage_new_issues`, `handoff_issue`, `close_sprint`, and related planning
tools), which compose operations the API does support and keep dry-run or
confirmation boundaries explicit.

---

## Notes

1. Tools marked "none" perform local text transformation and never call the GitHub API.
2. The `discover_ids` tool is required on first use to resolve project/field IDs; it caches results.
3. Bulk operations (`bulk_close_issues`, `bulk_update_items`, `bulk_assign`) combine multiple write calls — enforce the same permissions as single-item equivalents.
4. Workflow tools (`complete_issue`, `create_epic`, etc.) aggregate multiple operations and require the union of all sub-operation capabilities.

## Repository Provisioning

| Tool | Capabilities | Module |
|------|--------------|--------|
| `create_repository` | `repositories.write` | repositories.py |

`create_repository` creates a repository for an explicitly selected user or
organization owner. The caller must provide or inherit the owner, choose an
explicit visibility (`public`, `private`, or organization-only `internal`),
and may request an initial README, GitHub gitignore template, or license.
Duplicate names and invalid visibility combinations return classified
validation errors. Raw GitHub responses and credentials are never exposed.

For least privilege, repository creation should be performed with a token that
has repository administration permission for the selected owner. Do not grant
that permission to read-only automation tokens.

## Program-scale capability additions

The merge-readiness and repository-inspection tools are read-only and require
only the corresponding pull-request, Actions, or contents read capability.
Promotion PR creation, body-section upserts, and bulk traceability links are
write tools. `project_progress_report`, `project_items_consistency_check`,
and `epic_rollup` are read-only reports and inherit the minimum capabilities of
the data they aggregate. Access-level registration remains derived from
`core/capabilities.py`.
