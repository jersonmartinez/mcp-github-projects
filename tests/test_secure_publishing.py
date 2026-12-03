"""Offline contract tests for runtime reload and secure agent publishing."""

from __future__ import annotations

import json

import pytest

import core.config as config_module
from clients.gh_cli_client import CommandResult
from core.config import get_settings
from core.factory import use_service_factory
from core.runtime_config import effective_config_snapshot, inspect_config_drift, reload_runtime_config
from services.publish_policy import _documented_prefixes
from services.publish_operations import PublishOperationStore, fingerprint_payload, generated_operation_id
from tools.publishing import (
    CommitPatchInput,
    PreviewPatchInput,
    ValidatePublishPlanInput,
    _analyze_paths,
    _build_commit_plan,
    preview_patch,
    validate_publish_plan,
)

REPO = "repos/octo-org/octo-repo"
MAIN_SHA = "a" * 40


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def configured_target(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GH_PROJECT_ORG_NAME", "octo-org")
    monkeypatch.setenv("GH_PROJECT_REPO_NAME", "octo-repo")
    monkeypatch.setenv("GH_PROJECT_PROJECT_NUMBER", "7")
    monkeypatch.setenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", "feat/,fix/,docs/,chore/")
    monkeypatch.setenv("GH_PROJECT_WRITE_PATH_PREFIXES", "")
    monkeypatch.setenv("GH_PROJECT_ALLOWED_GITHUB_WORKFLOW_PATHS", "")
    monkeypatch.delenv("MCP_ACCESS_LEVEL", raising=False)
    get_settings.cache_clear()
    yield
    config_module._RUNTIME_SETTINGS_OVERRIDE = None
    get_settings.cache_clear()


class FakeGraphQL:
    async def execute_with_retry(self, query, variables=None, *, is_mutation=False):
        return {"data": {}}


class FakeGH:
    """Path-keyed GitHub fake supporting both JSON and raw responses."""

    def __init__(self, routes: dict[str, object], missing: set[str] | None = None):
        self.routes = routes
        self.missing = missing or set()
        self.calls: list[list[str]] = []

    async def run(self, args: list[str]) -> CommandResult:
        self.calls.append(args)
        target = next((arg for arg in args[1:] if arg.startswith("repos/")), "")
        key = target.split("?", 1)[0]
        if key in self.missing:
            from clients.gh_cli_client import CLIError

            raise CLIError("gh command failed: HTTP 404 Not Found", 404, "HTTP 404 Not Found")
        payload: object = {}
        for prefix in sorted(self.routes, key=len, reverse=True):
            if key == prefix or key.startswith(prefix + "/"):
                payload = self.routes[prefix]
                break
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return CommandResult(stdout=text, stderr="", return_code=0)


def _routes(policy: str | None = None) -> dict[str, object]:
    routes: dict[str, object] = {
        REPO: {"default_branch": "main", "permissions": {"push": True}},
        f"{REPO}/git/ref/heads/main": {"object": {"sha": MAIN_SHA}},
    }
    if policy is not None:
        routes[f"{REPO}/contents/.github/agent-policy.yaml"] = policy
    return routes


# ── Runtime configuration reload ────────────────────────────────────────────


@pytest.mark.anyio
async def test_runtime_config_detects_and_hot_reloads_branch_prefixes(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "GH_PROJECT_ORG_NAME=octo-org\n"
        "GH_PROJECT_REPO_NAME=octo-repo\n"
        "GH_PROJECT_PROJECT_NUMBER=7\n"
        "GH_PROJECT_WRITE_BRANCH_PREFIXES=chatbot/\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_PROJECT_CONFIG_FILE", str(env_file))
    monkeypatch.delenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", raising=False)
    get_settings.cache_clear()
    assert get_settings().branch_prefixes() == ("chatbot/",)
    assert inspect_config_drift()["in_sync"] is True

    env_file.write_text(env_file.read_text(encoding="utf-8").replace("chatbot/", "feat/,fix/"), encoding="utf-8")
    drift = inspect_config_drift()
    assert drift["requires_reload"] is True
    assert drift["changes"][0]["action"] == "hot_reload_available"
    assert drift["changes"][0]["config_key"] == "GH_PROJECT_WRITE_BRANCH_PREFIXES"

    result = await reload_runtime_config()
    assert "write_branch_prefixes" in result["applied"]
    assert get_settings().branch_prefixes() == ("feat/", "fix/")
    assert result["drift_after"]["in_sync"] is True


@pytest.mark.anyio
async def test_reload_applies_hot_key_removal_as_default_fallback(tmp_path, monkeypatch) -> None:
    """Deleting a hot key is drift too; reload must not retain the stale value."""
    env_file = tmp_path / "agent.env"
    base = (
        "GH_PROJECT_ORG_NAME=octo-org\n"
        "GH_PROJECT_REPO_NAME=octo-repo\n"
        "GH_PROJECT_PROJECT_NUMBER=7\n"
    )
    env_file.write_text(base + "GH_PROJECT_WRITE_BRANCH_PREFIXES=feat/\n", encoding="utf-8")
    monkeypatch.setenv("GH_PROJECT_CONFIG_FILE", str(env_file))
    monkeypatch.delenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", raising=False)
    get_settings.cache_clear()
    assert get_settings().branch_prefixes() == ("feat/",)

    env_file.write_text(base, encoding="utf-8")
    drift = inspect_config_drift()
    assert any(change["field"] == "write_branch_prefixes" for change in drift["changes"])
    result = await reload_runtime_config()
    assert "write_branch_prefixes" in result["applied"]
    assert get_settings().branch_prefixes() == ()
    assert result["drift_after"]["in_sync"] is True


@pytest.mark.anyio
async def test_runtime_config_reports_restart_required_without_applying_it(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "GH_PROJECT_ORG_NAME=octo-org\n"
        "GH_PROJECT_REPO_NAME=octo-repo\n"
        "GH_PROJECT_PROJECT_NUMBER=7\n"
        "MCP_ACCESS_LEVEL=write\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_PROJECT_CONFIG_FILE", str(env_file))
    get_settings.cache_clear()
    assert get_settings().access_level == "write"

    env_file.write_text(env_file.read_text(encoding="utf-8").replace("MCP_ACCESS_LEVEL=write", "MCP_ACCESS_LEVEL=full"), encoding="utf-8")
    result = await reload_runtime_config()
    assert result["applied"] == []
    assert result["requires_restart"][0]["field"] == "access_level"
    assert "Restart the MCP process/container" in result["requires_restart"][0]["remediation"]
    assert get_settings().access_level == "write"


def test_effective_config_snapshot_redacts_sensitive_values(monkeypatch) -> None:
    monkeypatch.setenv("MCP_CLIENT_KEY", "secret-client-key")
    monkeypatch.setenv("MCP_OTEL_EXPORTER_OTLP_ENDPOINT", "https://user:pass@otel.example.test")
    get_settings.cache_clear()
    snapshot = effective_config_snapshot()
    assert snapshot["client_key"] == "<configured>"
    assert snapshot["otel_exporter_endpoint"] == "<configured>"
    assert "secret-client-key" not in json.dumps(snapshot)
    assert "user:pass" not in json.dumps(snapshot)


# ── Publish planning and protected paths ────────────────────────────────────


@pytest.mark.anyio
async def test_validate_publish_plan_detects_repository_branch_policy_mismatch() -> None:
    policy = "branch_prefixes:\n  - feat/\n  - fix/\n"
    gh = FakeGH(_routes(policy))
    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch="chatbot/update-docs", paths=["docs/guide.md"], message="docs: update guide")
        )
    data = result["data"]
    assert data["can_publish"] is False
    assert any(blocker["code"] == "branch_rejected_by_mcp_allowlist" for blocker in data["blockers"])
    assert any(blocker["code"] == "branch_rejected_by_repository_policy" for blocker in data["blockers"])
    mismatch = next(blocker for blocker in data["blockers"] if blocker["code"] == "branch_rejected_by_mcp_allowlist")
    assert mismatch["requires_reload"] is True
    assert mismatch["config_key"] == "GH_PROJECT_WRITE_BRANCH_PREFIXES"


@pytest.mark.anyio
async def test_validate_publish_plan_accepts_intersecting_prefixes_and_builds_commit_plan() -> None:
    policy = "branch_prefixes: [feat/, fix/]\ncommit:\n  max_files_per_commit: 1\n"
    gh = FakeGH(_routes(policy))
    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch="feat/update-docs", paths=["docs/a.md", "docs/b.md"], message="docs: update guides")
        )
    data = result["data"]
    assert data["can_publish"] is True, data["blockers"]
    assert data["commit_count"] == 2
    assert data["commit_plan"][0]["paths"] == ["docs/a.md"]
    assert data["commit_plan"][1]["message"].endswith("(2/2)")
    assert data["branch"]["exists"] is False
    assert data["policy"]["max_files_per_commit"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("branch", ["feat/admin-login-logo-path", "fix/admin-login-logo-path"])
async def test_empty_mcp_prefix_fence_uses_repository_workflow_pattern(branch: str, monkeypatch) -> None:
    monkeypatch.setenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", "")
    get_settings.cache_clear()
    workflow = """
    if [[ ! "$BRANCH_NAME" =~ ^(feat|fix|docs|chore|refactor|ci|build|perf|test)/[a-z0-9][a-z0-9._-]*$ ]]; then
      exit 1
    fi
    """
    agents = """
    Branch naming prefixes:
    - `feat/`
    - `fix/`
    - `docs/`
    - `chore/`
    - `refactor/`
    - `ci/`
    - `build/`
    - `perf/`
    - `test/`
    """
    routes = _routes()
    routes[f"{REPO}/contents/AGENTS.md"] = agents
    routes[f"{REPO}/contents/.github/workflows"] = [
        {"path": ".github/workflows/pipeline-pr.yaml", "type": "file"}
    ]
    routes[f"{REPO}/contents/.github/workflows/pipeline-pr.yaml"] = workflow
    gh = FakeGH(routes, missing={f"{REPO}/contents/.github/agent-policy.yaml", f"{REPO}/contents/CONTRIBUTING.md"})

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch=branch, paths=["src/login.ts"], base_branch="main")
        )

    data = result["data"]
    assert data["can_publish"] is True, data["blockers"]
    assert data["policy"]["mcp_branch_prefixes"] == []
    assert data["policy"]["repository_branch_pattern"] == (
        "^(feat|fix|docs|chore|refactor|ci|build|perf|test)/[a-z0-9][a-z0-9._-]*$"
    )
    assert not any(warning["code"] == "mcp_repository_policy_mismatch" for warning in data["warnings"])


@pytest.mark.anyio
async def test_repository_workflow_pattern_rejects_invalid_suffix_without_global_prefix_fence(monkeypatch) -> None:
    monkeypatch.setenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", "")
    get_settings.cache_clear()
    workflow = 'if [[ ! "$BRANCH_NAME" =~ ^(feat|fix)/[a-z0-9][a-z0-9._-]*$ ]]; then exit 1; fi'
    routes = _routes()
    routes[f"{REPO}/contents/AGENTS.md"] = "Branch prefixes: `feat/`, `fix/`."
    routes[f"{REPO}/contents/.github/workflows"] = [
        {"path": ".github/workflows/pipeline-pr.yaml", "type": "file"}
    ]
    routes[f"{REPO}/contents/.github/workflows/pipeline-pr.yaml"] = workflow
    gh = FakeGH(routes, missing={f"{REPO}/contents/.github/agent-policy.yaml", f"{REPO}/contents/CONTRIBUTING.md"})

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch="feat/Admin-login-logo-path", paths=["src/login.ts"])
        )

    assert result["data"]["can_publish"] is False
    blocker = next(item for item in result["data"]["blockers"] if item["code"] == "branch_rejected_by_repository_policy")
    assert "repository branch pattern" in blocker["message"]


def test_commit_grouping_is_deterministic_and_oversized_file_is_explicit() -> None:
    entries = [
        {"path": "docs/a.md", "action": "write", "bytes": 100},
        {"path": "docs/b.md", "action": "write", "bytes": 100},
        {"path": "docs/huge.md", "action": "write", "bytes": 501},
    ]
    plan, blockers = _build_commit_plan(entries, max_files=2, max_bytes=500, message="docs: update")
    assert [group["paths"] for group in plan] == [["docs/a.md", "docs/b.md"], ["docs/huge.md"]]
    assert blockers == [
        {
            "code": "file_exceeds_commit_byte_limit",
            "message": "'docs/huge.md' is 501 bytes, above the per-commit limit of 500.",
            "remediation": "Split or reduce that file change; a single file cannot be split across commits safely.",
            "path": "docs/huge.md",
        }
    ]


@pytest.mark.anyio
async def test_workflow_publish_requires_explicit_dangerous_confirmation(monkeypatch) -> None:
    monkeypatch.setenv("MCP_ACCESS_LEVEL", "dangerous_write")
    monkeypatch.setenv("GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION", "true")
    get_settings.cache_clear()
    policy = "branch_prefixes: [feat/]\n"
    gh = FakeGH(_routes(policy))
    params = ValidatePublishPlanInput(
        branch="feat/update-ci",
        paths=[".github/workflows/ci.yaml"],
        message="ci: update workflow",
    )
    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        unconfirmed = await validate_publish_plan(params)
        confirmed = await validate_publish_plan(
            params.model_copy(update={"confirm_protected": True, "confirm_dangerous": True})
        )
    assert unconfirmed["data"]["can_publish"] is False
    assert {blocker["code"] for blocker in unconfirmed["data"]["blockers"]} == {
        "confirmation_required",
        "dangerous_write_required",
    }
    assert confirmed["data"]["can_publish"] is True, confirmed["data"]["blockers"]
    assert confirmed["data"]["required_confirmations"] == ["dangerous_write", "protected_paths"]


def test_protected_paths_require_dangerous_access_even_with_confirmation(monkeypatch) -> None:
    monkeypatch.setenv("GH_PROJECT_ALLOW_WORKFLOW_WRITE_WITH_CONFIRMATION", "true")
    get_settings.cache_clear()
    entries = [{"path": ".github/workflows/ci.yaml", "action": "write", "bytes": 1}]
    blockers, _warnings, protected = _analyze_paths(
        entries,
        repository_policy=type("Policy", (), {"protected_patterns": ()})(),
        confirm_protected=True,
        confirm_dangerous=True,
    )
    assert protected == [".github/workflows/ci.yaml"]
    assert any(blocker["code"] == "dangerous_write_required" for blocker in blockers)


# ── Patch preview and idempotency metadata ──────────────────────────────────


@pytest.mark.anyio
async def test_preview_patch_applies_in_memory_without_writes() -> None:
    patch = (
        "diff --git a/docs/a.txt b/docs/a.txt\n"
        "--- a/docs/a.txt\n"
        "+++ b/docs/a.txt\n"
        "@@ -1,3 +1,3 @@\n"
        " one\n"
        "-two\n"
        "+2\n"
        " three\n"
    )
    gh = FakeGH(
        {
            f"{REPO}/git/ref/heads/feat/update-docs": {"object": {"sha": MAIN_SHA}},
            f"{REPO}/contents/docs/a.txt": "one\ntwo\nthree\n",
        }
    )
    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await preview_patch(
            PreviewPatchInput(branch="feat/update-docs", patch=patch, expected_head_sha=MAIN_SHA)
        )
    assert result["data"]["applies_cleanly"] is True
    assert result["data"]["files"][0]["path"] == "docs/a.txt"
    assert "content" not in result["data"]["files"][0]
    assert not any(call[:2] == ["api", "--method"] for call in gh.calls)


def test_operation_store_is_idempotency_keyed_and_secret_free(tmp_path) -> None:
    store = PublishOperationStore(tmp_path)
    operation_id = generated_operation_id({"repository": "octo/repo", "branch": "feat/x", "request": "fingerprint"})
    fingerprint = fingerprint_payload({"a": 1, "b": [2]})
    store.save(
        {
            "operation_id": operation_id,
            "request_fingerprint": fingerprint,
            "status": "unknown",
            "repository": "octo/repo",
            "branch": "feat/x",
        }
    )
    loaded = store.load(operation_id)
    assert loaded is not None
    assert store.compare_fingerprint(loaded, fingerprint) is True
    assert store.compare_fingerprint(loaded, fingerprint_payload({"a": 1})) is False
    text = (tmp_path / f"{operation_id}.json").read_text(encoding="utf-8")
    assert "patch" not in text and "content" not in text


class SequencedCommitGraphQL:
    """GraphQL fake whose createCommitOnBranch calls advance the branch head."""

    def __init__(self) -> None:
        self.expected: list[str] = []
        self.shas = ["c" * 40, "d" * 40]
        self.calls: list[dict] = []

    async def execute_with_retry(self, query, variables=None, *, is_mutation=False):
        variables = variables or {}
        self.calls.append(variables)
        head = variables["input"]["expectedHeadOid"]
        self.expected.append(head)
        sha = self.shas[len(self.calls) - 1]
        return {"createCommitOnBranch": {"commit": {"oid": sha, "url": f"https://example.test/{sha}"}}}


@pytest.mark.anyio
async def test_commit_patch_splits_commits_and_replays_completed_operation(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GH_PROJECT_PUBLISH_MAX_FILES_PER_COMMIT", "1")
    monkeypatch.setenv("GH_PROJECT_PUBLISH_OPERATIONS_DIR", str(tmp_path))
    get_settings.cache_clear()
    patch = (
        "diff --git a/docs/a.txt b/docs/a.txt\n"
        "--- a/docs/a.txt\n"
        "+++ b/docs/a.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " a1\n"
        "-a2\n"
        "+A2\n"
        "diff --git a/docs/b.txt b/docs/b.txt\n"
        "--- a/docs/b.txt\n"
        "+++ b/docs/b.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " b1\n"
        "-b2\n"
        "+B2\n"
    )
    branch_head = "b" * 40
    missing = {
        f"{REPO}/contents/.github/agent-policy.yaml",
        f"{REPO}/contents/AGENTS.md",
        f"{REPO}/contents/CONTRIBUTING.md",
    }
    gh = FakeGH(
        {
            REPO: {"default_branch": "main", "permissions": {"push": True}},
            f"{REPO}/git/ref/heads/main": {"object": {"sha": MAIN_SHA}},
            f"{REPO}/git/ref/heads/feat/publish": {"object": {"sha": branch_head}},
            f"{REPO}/contents/docs/a.txt": "a1\na2\n",
            f"{REPO}/contents/docs/b.txt": "b1\nb2\n",
        },
        missing=missing,
    )
    graphql = SequencedCommitGraphQL()
    params = CommitPatchInput(
        branch="feat/publish",
        base_branch="main",
        message="docs: update two files",
        patch=patch,
        expected_head_sha=branch_head,
        operation_id="pub-test-two-files",
    )
    from tools.publishing import commit_patch

    with use_service_factory(gh_client=gh, graphql_client=graphql):
        first = await commit_patch(params)
        calls_after_first = len(graphql.calls)
        replay = await commit_patch(params)

    assert first["ok"] is True, first
    assert first["data"]["commit_count"] == 2
    assert [commit["paths"] for commit in first["data"]["commits"]] == [["docs/a.txt"], ["docs/b.txt"]]
    assert graphql.expected == [branch_head, "c" * 40]
    assert calls_after_first == 2
    assert replay["data"]["idempotent_replay"] is True
    assert len(graphql.calls) == 2
    record = json.loads((tmp_path / "pub-test-two-files.json").read_text(encoding="utf-8"))
    assert record["status"] == "completed"
    assert "patch" not in record and "content" not in record


@pytest.mark.anyio
async def test_commit_patch_validates_invalid_branch_before_creating_it(tmp_path, monkeypatch) -> None:
    """A policy-invalid branch is rejected before the branch-create mutation."""
    monkeypatch.setenv("GH_PROJECT_PUBLISH_OPERATIONS_DIR", str(tmp_path))
    get_settings.cache_clear()
    patch = (
        "diff --git a/docs/a.txt b/docs/a.txt\n"
        "--- a/docs/a.txt\n"
        "+++ b/docs/a.txt\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    missing = {
        f"{REPO}/git/ref/heads/chatbot/not-allowed",
        f"{REPO}/contents/.github/agent-policy.yaml",
        f"{REPO}/contents/AGENTS.md",
        f"{REPO}/contents/CONTRIBUTING.md",
    }
    gh = FakeGH(
        {
            REPO: {"default_branch": "main", "permissions": {"push": True}},
            f"{REPO}/git/ref/heads/main": {"object": {"sha": MAIN_SHA}},
            f"{REPO}/contents/docs/a.txt": "old\n",
        },
        missing=missing,
    )
    from tools.publishing import commit_patch

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await commit_patch(
            CommitPatchInput(
                branch="chatbot/not-allowed",
                base_branch="main",
                message="docs: update",
                patch=patch,
                expected_head_sha=MAIN_SHA,
                operation_id="pub-invalid-branch",
                create_branch_if_missing=True,
            )
        )

    assert result["ok"] is False
    assert result["code"] == "publish_validation_failed"
    assert any(
        blocker["code"] == "branch_rejected_by_mcp_allowlist"
        for blocker in result["details"]["blockers"]
    )
    assert not any(
        "--method" in call and any("git/refs" in str(arg) for arg in call)
        for call in gh.calls
    )
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.anyio
async def test_validate_publish_plan_rejects_mixed_patch_and_full_file_inputs() -> None:
    patch = (
        "diff --git a/docs/a.txt b/docs/a.txt\n"
        "--- a/docs/a.txt\n"
        "+++ b/docs/a.txt\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    gh = FakeGH(_routes())
    from tools.repository_content import FileChange

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(
                branch="feat/mixed-inputs",
                patch=patch,
                files=[FileChange(path="docs/b.txt", content="full")],
                overwrite_acknowledged=True,
                message="docs: mixed",
            )
        )
    assert result["data"]["can_publish"] is False
    assert any(blocker["code"] == "mixed_change_representations" for blocker in result["data"]["blockers"])


@pytest.mark.anyio
async def test_reload_requires_acknowledgement_when_restart_keys_are_present(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "GH_PROJECT_ORG_NAME=octo-org\n"
        "GH_PROJECT_REPO_NAME=octo-repo\n"
        "GH_PROJECT_PROJECT_NUMBER=7\n"
        "GH_PROJECT_WRITE_BRANCH_PREFIXES=chatbot/\n"
        "MCP_ACCESS_LEVEL=write\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_PROJECT_CONFIG_FILE", str(env_file))
    monkeypatch.delenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", raising=False)
    monkeypatch.delenv("MCP_ACCESS_LEVEL", raising=False)
    get_settings.cache_clear()
    assert get_settings().branch_prefixes() == ("chatbot/",)

    env_file.write_text(
        env_file.read_text(encoding="utf-8")
        .replace("chatbot/", "feat/")
        .replace("MCP_ACCESS_LEVEL=write", "MCP_ACCESS_LEVEL=read"),
        encoding="utf-8",
    )
    refused = await reload_runtime_config()
    assert refused["applied"] == []
    assert get_settings().branch_prefixes() == ("chatbot/",)

    applied = await reload_runtime_config(acknowledge_restart_required=True)
    assert applied["applied"] == ["write_branch_prefixes"]
    assert get_settings().branch_prefixes() == ("feat/",)
    assert get_settings().access_level == "write"


@pytest.mark.anyio
async def test_recover_publish_operation_verifies_and_resumes_only_missing_paths(tmp_path, monkeypatch) -> None:
    """Recovery hash-verifies remote state and skips already verified files."""
    monkeypatch.setenv("GH_PROJECT_PUBLISH_OPERATIONS_DIR", str(tmp_path))
    get_settings.cache_clear()
    patch = (
        "diff --git a/docs/a.txt b/docs/a.txt\n"
        "--- a/docs/a.txt\n"
        "+++ b/docs/a.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " a1\n"
        "-a2\n"
        "+A2\n"
        "diff --git a/docs/b.txt b/docs/b.txt\n"
        "--- a/docs/b.txt\n"
        "+++ b/docs/b.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " b1\n"
        "-b2\n"
        "+B2\n"
    )
    import hashlib

    def digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    operation_id = "pub-resume-two-files"
    store = PublishOperationStore(tmp_path)
    store.save(
        {
            "operation_id": operation_id,
            "status": "unknown",
            "request_fingerprint": fingerprint_payload({"operation": operation_id}),
            "repository": "octo-org/octo-repo",
            "branch": "feat/publish",
            "base_branch": "main",
            "message_headline": "docs: update two files",
            "patch_sha256": digest(patch),
            "expected_files": {
                "docs/a.txt": {"action": "write", "sha256": digest("a1\nA2\n")},
                "docs/b.txt": {"action": "write", "sha256": digest("b1\nB2\n")},
            },
            "commits_completed": [],
        }
    )
    branch_head = "e" * 40
    missing = {
        f"{REPO}/contents/.github/agent-policy.yaml",
        f"{REPO}/contents/AGENTS.md",
        f"{REPO}/contents/CONTRIBUTING.md",
    }
    gh = FakeGH(
        {
            REPO: {"default_branch": "main", "permissions": {"push": True}},
            f"{REPO}/git/ref/heads/main": {"object": {"sha": MAIN_SHA}},
            f"{REPO}/git/ref/heads/feat/publish": {"object": {"sha": branch_head}},
            f"{REPO}/contents/docs/a.txt": "a1\nA2\n",
            f"{REPO}/contents/docs/b.txt": "b1\nb2\n",
        },
        missing=missing,
    )
    graphql = SequencedCommitGraphQL()
    from tools.publishing import RecoverPublishOperationInput, recover_publish_operation

    with use_service_factory(gh_client=gh, graphql_client=graphql):
        inspection = await recover_publish_operation(
            RecoverPublishOperationInput(operation_id=operation_id)
        )
        resumed = await recover_publish_operation(
            RecoverPublishOperationInput(operation_id=operation_id, patch=patch, resume=True)
        )

    assert inspection["data"]["verified_paths"] == ["docs/a.txt"]
    assert inspection["data"]["mismatches"] == [{"path": "docs/b.txt", "code": "content_missing_or_mismatch"}]
    assert inspection["data"]["can_resume"] is True
    assert resumed["ok"] is True, resumed
    assert len(graphql.calls) == 1
    additions = graphql.calls[0]["input"]["fileChanges"]["additions"]
    assert [item["path"] for item in additions] == ["docs/b.txt"]
    assert store.load(operation_id)["status"] == "completed"


@pytest.mark.anyio
async def test_diagnose_setup_reports_redacted_token_and_structured_checks(monkeypatch) -> None:
    """Diagnostics expose credential presence and health, never token material."""
    from types import SimpleNamespace

    from tools.meta.runtime_config import EmptyInput, diagnose_setup

    class Factory:
        async def token(self):
            return "secret-token-for-test"

        def gh(self):
            return FakeGH({REPO: {"default_branch": "main", "permissions": {"push": True}}})

        async def graphql(self):
            return FakeGraphQL()

        async def discovery_service(self, graphql, context=None):
            del graphql, context
            return SimpleNamespace(
                get_cached_or_discover=AsyncMock(
                    return_value=SimpleNamespace(project_id="PVT_test", fields={"Status": object()})
                )
            )

    from unittest.mock import AsyncMock

    monkeypatch.setattr("tools.meta.runtime_config.get_service_factory", lambda: Factory())
    result = await diagnose_setup(EmptyInput())

    assert result["ok"] is True
    data = result["data"]
    assert data["checks"]["token"]["status"] == "ok"
    assert data["checks"]["token"]["value"] == "<redacted>"
    assert "secret-token-for-test" not in json.dumps(result)
    assert data["checks"]["repository"]["status"] == "ok"
    assert data["capabilities"]["dangerous_write_enabled"] is False


@pytest.mark.anyio
async def test_validate_publish_plan_uses_workflow_and_doc_branch_conventions() -> None:
    """Without agent-policy.yaml, CI validators and contributor docs are inspected."""
    workflow = """
    steps:
      - run: |
          PATTERN='^(feat|fix|docs)/([a-z0-9]+(-[a-z0-9]+)*)$'
          if [[ \"$BRANCH\" =~ $PATTERN ]]; then exit 0; else exit 1; fi
    """
    agents = """
    Branch naming — `<type>/<slug>`, where `<type>` is one of:
    `feat`, `fix`, `docs`, `chore`.
    """
    routes = _routes()
    routes[f"{REPO}/contents/AGENTS.md"] = agents
    routes[f"{REPO}/contents/.github/workflows"] = [
        {"path": ".github/workflows/pr-checks.yaml", "type": "file"}
    ]
    routes[f"{REPO}/contents/.github/workflows/pr-checks.yaml"] = workflow
    gh = FakeGH(routes, missing={f"{REPO}/contents/.github/agent-policy.yaml", f"{REPO}/contents/CONTRIBUTING.md"})

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        rejected = await validate_publish_plan(
            ValidatePublishPlanInput(branch="chore/update-docs", paths=["docs/a.md"], message="docs: update")
        )
        accepted = await validate_publish_plan(
            ValidatePublishPlanInput(branch="feat/update-docs", paths=["docs/a.md"], message="docs: update")
        )

    assert any(blocker["code"] == "branch_rejected_by_repository_policy" for blocker in rejected["data"]["blockers"])
    assert accepted["data"]["can_publish"] is True, accepted["data"]["blockers"]
    assert accepted["data"]["policy"]["repository_branch_prefixes"] == ["docs/", "feat/", "fix/"]


def test_documented_prefix_parser_splits_inline_type_alternation() -> None:
    agents = (
        "PR branch naming uses `<type>` in "
        "`feat|fix|docs|chore|refactor|ci|build|perf|test`."
    )
    assert _documented_prefixes(agents) == {
        "feat/", "fix/", "docs/", "chore/", "refactor/", "ci/", "build/", "perf/", "test/",
    }


@pytest.mark.anyio
@pytest.mark.parametrize("branch", ["feat/admin-login-logo-path", "fix/admin-login-logo-path"])
async def test_workflow_and_agent_type_list_override_incomplete_contributor_prefix_parse(
    branch: str,
) -> None:
    """A precise agent type list must not lose a prefix found incompletely in CONTRIBUTING."""
    workflow = (
        'if [[ ! "$BRANCH_NAME" =~ '
        '^(feat|fix|docs|chore|refactor|ci|build|perf|test)/'
        '[a-z0-9][a-z0-9._-]*$ ]]; then exit 1; fi'
    )
    agents = (
        "PR branch naming requires `<type>` from "
        "`feat|fix|docs|chore|refactor|ci|build|perf|test`."
    )
    contributing = (
        "Branch prefixes: `fix/`, `docs/`, `chore/`, `refactor/`, "
        "`ci/`, `build/`, `perf/`, `test/`."
    )
    routes = _routes()
    routes[f"{REPO}/contents/AGENTS.md"] = agents
    routes[f"{REPO}/contents/CONTRIBUTING.md"] = contributing
    routes[f"{REPO}/contents/.github/workflows"] = [
        {"path": ".github/workflows/pipeline-pr.yaml", "type": "file"}
    ]
    routes[f"{REPO}/contents/.github/workflows/pipeline-pr.yaml"] = workflow
    gh = FakeGH(routes, missing={f"{REPO}/contents/.github/agent-policy.yaml"})

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch=branch, paths=["src/login.ts"], base_branch="main")
        )

    data = result["data"]
    assert data["can_publish"] is True, data["blockers"]
    assert data["policy"]["repository_branch_prefixes"] == [
        "build/", "chore/", "ci/", "docs/", "feat/", "fix/", "perf/", "refactor/", "test/",
    ]


@pytest.mark.anyio
async def test_recover_publish_operation_never_treats_missing_branch_as_deleted(tmp_path, monkeypatch) -> None:
    """A missing branch must not satisfy deletion expectations or permit unsafe resume."""
    monkeypatch.setenv("GH_PROJECT_PUBLISH_OPERATIONS_DIR", str(tmp_path))
    get_settings.cache_clear()
    operation_id = "pub-missing-branch"
    store = PublishOperationStore(tmp_path)
    store.save(
        {
            "operation_id": operation_id,
            "status": "unknown",
            "request_fingerprint": fingerprint_payload({"operation": operation_id}),
            "repository": "octo-org/octo-repo",
            "branch": "feat/delete-file",
            "base_branch": "main",
            "message_headline": "docs: remove obsolete file",
            "patch_sha256": "0" * 64,
            "expected_files": {"docs/old.txt": {"action": "delete", "sha256": ""}},
            "commits_completed": [],
        }
    )
    gh = FakeGH(
        {REPO: {"default_branch": "main", "permissions": {"push": True}}},
        missing={f"{REPO}/git/ref/heads/feat/delete-file"},
    )
    from tools.publishing import RecoverPublishOperationInput, recover_publish_operation

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        inspection = await recover_publish_operation(RecoverPublishOperationInput(operation_id=operation_id))

    assert inspection["data"]["branch_exists"] is False
    assert inspection["data"]["verified_paths"] == []
    assert inspection["data"]["can_resume"] is False
    assert inspection["data"]["status"] == "unknown"
    assert store.load(operation_id)["status"] == "unknown"


@pytest.mark.anyio
async def test_runtime_config_detects_removed_file_key_as_drift(tmp_path, monkeypatch) -> None:
    """Deleting a hot key from disk must not leave its old value invisible."""
    env_file = tmp_path / "agent.env"
    env_file.write_text(
        "GH_PROJECT_ORG_NAME=octo-org\n"
        "GH_PROJECT_REPO_NAME=octo-repo\n"
        "GH_PROJECT_PROJECT_NUMBER=7\n"
        "GH_PROJECT_WRITE_BRANCH_PREFIXES=feat/\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GH_PROJECT_CONFIG_FILE", str(env_file))
    monkeypatch.delenv("GH_PROJECT_WRITE_BRANCH_PREFIXES", raising=False)
    get_settings.cache_clear()
    assert get_settings().branch_prefixes() == ("feat/",)

    env_file.write_text(
        "GH_PROJECT_ORG_NAME=octo-org\n"
        "GH_PROJECT_REPO_NAME=octo-repo\n"
        "GH_PROJECT_PROJECT_NUMBER=7\n",
        encoding="utf-8",
    )
    drift = inspect_config_drift()
    change = next((item for item in drift["changes"] if item["field"] == "write_branch_prefixes"), None)
    assert change is not None
    assert change["action"] == "hot_reload_available"

    result = await reload_runtime_config()
    assert "write_branch_prefixes" in result["applied"]
    assert get_settings().branch_prefixes() == ()
    assert result["drift_after"]["in_sync"] is True


@pytest.mark.anyio
async def test_validate_publish_plan_fail_closes_on_conflicting_branch_conventions() -> None:
    """Disjoint human/CI branch rules are a contradiction, not a bypass."""
    workflow = "PATTERN='^(fix)/([a-z0-9]+(-[a-z0-9]+)*)$'"
    agents = "Branch naming — type is one of: `feat`."
    routes = _routes()
    routes[f"{REPO}/contents/AGENTS.md"] = agents
    routes[f"{REPO}/contents/.github/workflows"] = [
        {"path": ".github/workflows/pr-checks.yaml", "type": "file"}
    ]
    routes[f"{REPO}/contents/.github/workflows/pr-checks.yaml"] = workflow
    gh = FakeGH(routes, missing={f"{REPO}/contents/.github/agent-policy.yaml", f"{REPO}/contents/CONTRIBUTING.md"})

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch="feat/update-docs", paths=["docs/a.md"], message="docs: update")
        )

    assert result["data"]["can_publish"] is False
    assert any(blocker["code"] == "conflicting_repository_branch_policy" for blocker in result["data"]["blockers"])


def test_commit_grouping_suffixes_headline_without_duplicating_body_into_it() -> None:
    entries = [
        {"path": "docs/a.md", "action": "write", "bytes": 1},
        {"path": "docs/b.md", "action": "write", "bytes": 1},
    ]
    plan, blockers = _build_commit_plan(entries, max_files=1, max_bytes=1000, message="docs: update\n\nDetailed body")
    assert blockers == []
    assert plan[0]["message"].splitlines()[0] == "docs: update (1/2)"
    assert plan[1]["message"].splitlines()[0] == "docs: update (2/2)"
    assert plan[0]["message"].endswith("Detailed body")


def test_runtime_validation_error_redacts_credential_like_values() -> None:
    from core.runtime_config import _redact_validation_error

    token = "ghp_abcdefghijklmnopqrstuvwxyz123456"
    redacted = _redact_validation_error(f"invalid input {token}", {"GITHUB_TOKEN": token})
    assert token not in redacted
    assert "<redacted>" in redacted


# ── Branch prefixes vs. folder names in contributor docs ───────────────────


def test_documented_prefix_parser_ignores_folder_names_outside_branch_text() -> None:
    """`docs/` or `test/` that name folders must not become branch prefixes."""
    agents = (
        "## Review rules\n\n"
        "- `DOC`: documentation (`docs/` is published to the wiki).\n"
        "- Unit tests live in `test/` and fixtures in `build/`.\n"
    )
    assert _documented_prefixes(agents) == set()


def test_documented_prefix_parser_accepts_slashed_prefixes_in_branch_text() -> None:
    agents = "Branch prefixes: `feat/`, `fix/`, `docs/`."
    assert _documented_prefixes(agents) == {"feat/", "fix/", "docs/"}


def test_documented_prefix_parser_understands_spanish_branch_naming() -> None:
    agents = "Convención de nombres de rama: usa el prefijo `feat/`, `fix/` o `chore/`."
    assert _documented_prefixes(agents) == {"feat/", "fix/", "chore/"}


def test_documented_prefix_parser_requires_whole_word_branch_markers() -> None:
    """"programa" contains "rama" but says nothing about branches."""
    agents = "El programa usa `docs/` para la documentación y su nombre es fijo."
    assert _documented_prefixes(agents) == set()


@pytest.mark.anyio
async def test_folder_mention_in_agents_does_not_narrow_workflow_prefixes() -> None:
    """A folder named in AGENTS.md must not intersect the CI validator down to that folder."""
    workflow = """
    steps:
      - run: |
          PATTERN='^(feat|fix|docs|chore|ci)/([a-z0-9]+(-[a-z0-9]+)*)$'
          if [[ \"$BRANCH\" =~ $PATTERN ]]; then exit 0; else exit 1; fi
    """
    agents = "Instructions for agents.\n\n- `DOC`: documentation (`docs/` is published to the wiki).\n"
    routes = _routes()
    routes[f"{REPO}/contents/AGENTS.md"] = agents
    routes[f"{REPO}/contents/.github/workflows"] = [
        {"path": ".github/workflows/check-branch-name.yml", "type": "file"}
    ]
    routes[f"{REPO}/contents/.github/workflows/check-branch-name.yml"] = workflow
    gh = FakeGH(routes, missing={f"{REPO}/contents/.github/agent-policy.yaml", f"{REPO}/contents/CONTRIBUTING.md"})

    with use_service_factory(gh_client=gh, graphql_client=FakeGraphQL()):
        result = await validate_publish_plan(
            ValidatePublishPlanInput(branch="fix/repo-config", paths=["docs/a.md"], message="fix: config")
        )

    assert result["data"]["can_publish"] is True, result["data"]["blockers"]
    assert result["data"]["policy"]["repository_branch_prefixes"] == ["chore/", "ci/", "docs/", "feat/", "fix/"]


def test_workflow_prefix_parser_accepts_escaped_slash() -> None:
    from services.publish_policy import _workflow_prefixes

    workflow = (
        "PATTERN='^(feature|feat|fix|docs|chore|ci)\\/([a-z0-9]+(-[a-z0-9]+)*)$'\n"
        'if [[ "$BRANCH" =~ $PATTERN ]]; then exit 0; fi\n'
    )
    assert _workflow_prefixes(workflow) == {"feature/", "feat/", "fix/", "docs/", "chore/", "ci/"}
