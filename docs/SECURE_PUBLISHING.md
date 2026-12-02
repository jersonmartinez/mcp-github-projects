# Secure agent publishing

This server can be used as a controlled publication layer for autonomous agents,
not only as a collection of GitHub API wrappers. The secure-publishing flow is
additive: `create_branch`, `commit_files`, and `create_pull_request` remain
available and backwards compatible.

## Architecture

The publication path has four explicit stages:

1. **Inspect runtime state** with `get_runtime_config`, `reload_config`, and
   `diagnose_setup`.
2. **Validate before writing** with `validate_publish_plan`.
3. **Preview and apply patches** with `preview_patch` and `commit_patch`.
4. **Reconcile uncertainty** with `recover_publish_operation` before any retry.

The server never returns tokens, request headers, patch contents, or file
contents in publish-operation records or audit events. Patch application uses
GitHub's optimistic `expectedHeadOid`; mutation errors are not retried blindly.

## Runtime configuration control plane

`get_runtime_config` returns the effective non-secret configuration, a stable
fingerprint, the source file metadata, hot-reloadable keys, and per-key drift.
Security-sensitive settings are redacted.

`reload_config` hot-applies only call-time policy keys such as:

- target/repository selection;
- branch/path write fences;
- publish grouping limits;
- protected-path policy;
- retry/timeouts/cache behavior;
- default metadata behavior.

It never hot-swaps process boundaries such as transport, authentication,
middleware, logging, tool profile, access level, or the registered tool set.
Those keys are returned as `restart_required` with exact remediation. When any
restart-required change is present, no partial hot reload is applied unless the
caller explicitly passes `acknowledge_restart_required=true`; this prevents a
mixed security state from being mistaken for a complete configuration apply. If
a process environment variable shadows a file value, the change is reported as
`env_shadowed`; editing the file alone cannot solve that state.

`diagnose_setup` reports redacted token presence (never exposed),
repository access, Project V2 discovery, configuration drift, version, access
level, and tool exposure. A failed check is part of the structured response; it
is not an opaque process exit.

Use `GH_PROJECT_CONFIG_FILE` when the runtime source is not the default `.env`.

## Repository agent policy

When present, the target repository's `.github/agent-policy.yaml` is an
additional publication policy. Example:

```yaml
branch_prefixes:
  - feat/
  - fix/
  - docs/
  - chore/
  - refactor/
  - test/
  - ci/
  - perf/
  - build/
  - revert/
branch_pattern: '^(feat|fix|docs|chore|refactor|ci|build|perf|test)/[a-z0-9][a-z0-9._-]*$'
protected_paths:
  - .github/workflows/**
commit:
  max_files_per_commit: 25
  max_bytes: 500000
  require_conventional_commits: true
```

`GH_PROJECT_WRITE_BRANCH_PREFIXES` is an optional additional MCP-wide fence;
it is unset by default so one repository's conventions do not constrain every
other target. When configured, the same fence applies to `create_branch`,
`commit_files`, `create_pull_request`, and `validate_publish_plan`. Repository
policy remains independently enforced by all four operations. If no explicit
policy exists, the server inspects branch-name validators in
`.github/workflows/*.yml|yaml` together with conventions documented in
`AGENTS.md` or `CONTRIBUTING.md`. When documentation and CI both define
prefixes, their intersection is enforced as a fail-safe. A complete anchored
type/slug regex found in a workflow validator is also applied, preserving
suffix constraints such as lowercase-only branch descriptions.

## Recommended agent flow

```text
1. diagnose_setup {}
2. get_runtime_config {}
3. validate_publish_plan {
     "base_branch": "main",
     "branch": "feat/update-agent-docs",
     "operation_type": "commit_patch",
     "patch": "<unified diff>",
     "message": "docs: update agent publishing guide"
   }
4. preview_patch {
     "branch": "main",               // use base_branch when the publish branch does not exist yet
     "patch": "<unified diff>",
     "expected_head_sha": "<base head>"
   }
   // If the publish branch already exists, preview against that branch and its head instead.
5. commit_patch {
     "branch": "feat/update-agent-docs",
     "base_branch": "main",
     "patch": "<unified diff>",
     "message": "docs: update agent publishing guide",
     "expected_head_sha": "<branch/base head>",
     "operation_id": "pub-change-2026-0001",
     "create_branch_if_missing": true
   }
6. create_pull_request { "head": "feat/update-agent-docs", "base": "main", ... }
```

`validate_publish_plan` returns:

- `can_publish`;
- `blockers`, each with a stable `code` and actionable `remediation`;
- non-blocking `warnings` such as branch reuse or a branch behind its base;
- `required_confirmations`;
- a deterministic `commit_plan` split by file count and byte limits.

`preview_patch` performs no write. It reports whether every hunk applies and
returns output hashes, not content.

`commit_patch` is idempotent by `operation_id`. A completed operation replays
its original result. An `in_progress`, `unknown`, or `recovery_approved` record
cannot be retried directly; call `recover_publish_operation` first.

`create_branch` and `create_pull_request` now reconcile “already exists”
validation failures with read-only lookups. Branch reuse reports
`reused_existing: true` and the current head without repeating the mutation.
When an open PR exists for the same head/base, it is reused likewise and the
existing title/body are not silently altered.

## Protected paths and dangerous writes

`GH_PROJECT_PROTECTED_WRITE_PATHS` defaults to `.github/workflows/**`.
Repository policy can add more patterns. A protected path requires:

1. the path to pass the existing `.github` exact-path fence or the explicit
   workflow-confirmation gate;
2. `confirm_protected=true`;
3. `confirm_dangerous=true`;
4. dangerous-write level access.

`MCP_ACCESS_LEVEL=dangerous_write` is a least-privilege level for protected
publishing. It does not broaden the registered tool surface beyond `write` and
does not expose permanent-delete tools; those remain exclusive to the
backwards-compatible `full` level and still require their own `confirm=true`.
Do not enable either dangerous level merely to read or validate plans.

Workflow writes are not silently enabled. Set
`GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION=true` only in deployments
trusted to edit automation, keep exact workflow allowlists where practical,
and require confirmations. Protected publish operations write secret-free audit
records when `GH_PROJECT_PUBLISH_AUDIT_ENABLED=true`.

## Commit grouping and workspace isolation

`GH_PROJECT_PUBLISH_MAX_FILES_PER_COMMIT` and
`GH_PROJECT_PUBLISH_MAX_COMMIT_BYTES` bound each commit. Repository policy can
lower those limits. `validate_publish_plan` computes deterministic groups;
`commit_patch` executes them as separate optimistic commits. A single file
larger than the byte limit is a blocker because it cannot be split safely.

Patches are the preferred publication format when an agent works in a dirty or
stale worktree. A patch names only intended paths and applies only when context
matches the remote branch. Full-file `commit_files` remains supported for
compatibility, but `validate_publish_plan` requires overwrite acknowledgement
for full-file plans because they can replace newer remote work.

## Recovery and idempotency

Publish records live below `GH_PROJECT_PUBLISH_OPERATIONS_DIR` (or the cache
namespace). They contain metadata, hashes, completed commit SHAs, and expected
final file hashes—never contents or secrets.

If a mutation outcome is unknown:

1. Do **not** repeat `commit_patch` blindly.
2. Call `recover_publish_operation` with the same `operation_id`.
3. Inspect `verified_paths` and `mismatches`.
4. If safe, call it again with the exact original patch and `resume=true`.
5. If the patch fingerprint differs or content no longer matches, reconcile in
   GitHub or start a fresh validated operation.

Recovery verifies final file state by hash (or absence for deletions). Files
already verified are skipped during resume so partially applied groups are not
re-applied.

## Structured error examples

Pre-write validation blocker (inside the normal success envelope; validation
inspection itself succeeded):

```json
{
  "ok": true,
  "data": {
    "can_publish": false,
    "blockers": [
      {
        "code": "branch_rejected_by_mcp_allowlist",
        "message": "branch 'agent/update' must start with one of ['feat/', 'fix/']",
        "remediation": "Choose a branch below an allowed prefix or update GH_PROJECT_WRITE_BRANCH_PREFIXES and run reload_config.",
        "config_key": "GH_PROJECT_WRITE_BRANCH_PREFIXES",
        "config_path": ".env",
        "effective_value": ["feat/", "fix/"],
        "requires_reload": true
      }
    ]
  }
}
```

Unknown mutation state:

```json
{
  "ok": false,
  "error_type": "internal",
  "code": "publish_operation_unknown",
  "message": "Publish operation state is unknown after a mutation error",
  "remediation": "Run recover_publish_operation(operation_id=...) before any retry.",
  "retryable": false,
  "details": {"operation_id": "pub-..."}
}
```

Repository policy contradiction (a blocker when contributor documentation and
workflow validators have no safe intersection):

```json
{
  "code": "conflicting_repository_branch_policy",
  "message": "Repository documentation and workflow branch-name validators do not share any allowed branch prefix.",
  "remediation": "Add an explicit .github/agent-policy.yaml or align the contributor documentation and CI branch validator before publishing."
}
```

If an operator configured an additional MCP prefix fence and it has no overlap
with repository prefixes, validation surfaces `mcp_repository_policy_mismatch`
with `config_key`, `effective_value`, `expected_value`, and `requires_reload`.
With the default empty global fence, repository policy alone determines branch
prefixes.

## Configuration reference

| Variable | Default | Purpose |
|---|---:|---|
| `GH_PROJECT_WRITE_BRANCH_PREFIXES` | unset | Optional additional global branch-prefix fence; repository policy and GitHub permissions remain in force |
| `GH_PROJECT_CONFIG_FILE` | `.env` | Source file inspected for drift/reload |
| `GH_PROJECT_PUBLISH_MAX_FILES_PER_COMMIT` | `50` | Maximum files in one publish commit |
| `GH_PROJECT_PUBLISH_MAX_COMMIT_BYTES` | `1000000` | Maximum UTF-8 payload bytes in one commit |
| `GH_PROJECT_PUBLISH_OPERATIONS_DIR` | cache namespace | Recovery/audit record directory |
| `GH_PROJECT_PROTECTED_WRITE_PATHS` | `.github/workflows/**` | Glob patterns needing explicit confirmation |
| `GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION` | `false` | Opt-in workflow writes beyond exact allowlists |
| `GH_PROJECT_REQUIRE_PROTECTED_WRITE_CONFIRMATION` | `true` | Require protected-path confirmations |
| `GH_PROJECT_PUBLISH_AUDIT_ENABLED` | `true` | Persist secret-free protected-write audit records |

Transport, auth, logging, access level, tool profile, and server-instruction
changes require restart. Do not treat `reload_config` as a substitute for
redeploying process-bound security configuration.
