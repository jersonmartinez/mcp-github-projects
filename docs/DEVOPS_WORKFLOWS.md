# Creating and changing CI/CD workflows safely

This guide explains how an agent can propose or change GitHub Actions workflow
files through this server without weakening your repository.

## Principles

1. **Workflow files are protected.** `GH_PROJECT_PROTECTED_WRITE_PATHS`
   defaults to `.github/workflows/**`. Writes there need an explicit
   confirmation.
2. **Opt-in only.** `GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION` is
   `false` by default. Enable it only for deployments trusted to edit
   automation, and prefer exact path allowlists (`GH_PROJECT_ALLOWED_GITHUB_WORKFLOW_PATHS`)
   where practical.
3. **Never the default branch.** Changes land on a branch and are reviewed in a
   pull request. Repository policy (`.github/agent-policy.yaml`) can further
   restrict branch prefixes, protected paths and commit size.
4. **Plan, then apply.** Validate and preview before writing; apply with the
   expected head commit so a concurrent change is detected.
5. **A person reviews the pull request.** The agent does not approve or merge
   its own workflow changes.

## Step by step

1. `get_runtime_config` and `diagnose_setup`: confirm the target, access level
   and whether workflow writes are enabled.
2. `create_branch` from the default branch, using a name that matches the
   repository's branch policy.
3. `validate_publish_plan`: check paths, size and policy before any write.
4. `preview_patch`: review the exact diff of the workflow change.
5. `commit_patch` (or `commit_files`) with the expected head and, for protected
   paths, the confirmation the server asks for.
6. `create_pull_request`, then watch `get_pr_checks`.
7. After merge, a person decides whether to run it. `dispatch_workflow`,
   `rerun_workflow_run` and `cancel_workflow_run` are write-tier actions with
   real side effects. Confirm the ref and inputs with the user first.

## Checklist for workflow content

Ask the agent to apply, and reviewers to verify:

- Top-level `permissions:` is present and minimal (start with `contents: read`;
  raise per job only where needed).
- Third-party actions are pinned to a full commit SHA with a version comment.
- No secret values in the file. Reference `${{ secrets.NAME }}` only.
- Untrusted event data (titles, branch names, bodies) is passed through `env:`
  and not interpolated directly into `run:` scripts.
- `actions/checkout` uses `persist-credentials: false` unless the job pushes.
- Avoid `pull_request_target` combined with checking out the head of a pull
  request.
- Deploy jobs use environments and, where possible, OIDC instead of long-lived
  credentials.
- `timeout-minutes` and `concurrency` are set.

## Least privilege for the token

A token that may edit workflows needs more than a reader does. Classic tokens
need the `workflow` scope in addition to `repo`; fine-grained tokens need
Workflows (read and write). Create a separate, short-lived token for this
purpose and keep the everyday server instance at a lower access level. See
[CAPABILITIES.md](CAPABILITIES.md) and [SECURE_PUBLISHING.md](SECURE_PUBLISHING.md).

## What this server does not do

It does not lint workflow YAML for you. Run your own linters (for example
`yamllint`, `actionlint` or `zizmor`) in CI before merging.
