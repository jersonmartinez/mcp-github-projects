"""Redaction, destructive annotations and dry-run gates for CI/CD write tools."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.access import HIGH_IMPACT_TOOLS, ToolAccess, classify, is_destructive  # noqa: E402
from core.hardening import redact_sensitive  # noqa: E402
from core.capabilities import TOOL_CAPABILITIES  # noqa: E402
from test_ci_tools import REPO, RoutingGH, _with, configured_target  # noqa: E402,F401
from tools.ci.actions import (  # noqa: E402
    CancelWorkflowRunInput,
    CreateDeploymentInput,
    DispatchWorkflowInput,
    MergePullRequestInput,
    RerunWorkflowRunInput,
    cancel_workflow_run,
    create_deployment,
    dispatch_workflow,
    merge_pull_request,
    rerun_workflow_run,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("prefix", ["ghp_", "gho_", "ghu_", "ghr_", "ghs_", "github_pat_"])
def test_every_github_token_prefix_is_redacted(prefix: str) -> None:
    secret = f"{prefix}AbCdEf0123456789xyz"
    for text in (secret, f"error: bad credentials {secret}.", f"url=https://x/{secret}/y"):
        assert secret not in redact_sensitive(text)


def test_non_token_text_is_untouched() -> None:
    assert redact_sensitive("ghp is a prefix, ghost_user ok") == "ghp is a prefix, ghost_user ok"


def test_high_impact_tools_are_destructive_but_stay_write() -> None:
    for name in HIGH_IMPACT_TOOLS:
        assert name in TOOL_CAPABILITIES, name
        assert classify(name) is ToolAccess.WRITE
        assert is_destructive(name)


def test_reads_and_ordinary_writes_are_not_destructive() -> None:
    assert not is_destructive("get_pr_checks")
    assert not is_destructive("comment_issue")
    assert is_destructive("delete_issue")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fn", "params"),
    [
        (rerun_workflow_run, RerunWorkflowRunInput(run_id=5, dry_run=True)),
        (cancel_workflow_run, CancelWorkflowRunInput(run_id=5, dry_run=True)),
        (create_deployment, CreateDeploymentInput(ref="main", environment="staging", dry_run=True)),
        (
            dispatch_workflow,
            DispatchWorkflowInput(workflow="ci.yaml", ref="main", inputs={"a": "1"}, dry_run=True),
        ),
    ],
)
async def test_dry_run_makes_no_mutating_call(fn, params) -> None:
    gh = RoutingGH()
    result = await _with(gh, fn, params)
    assert result["ok"] is True
    assert result["data"]["dry_run"] is True and result["data"]["executed"] is False
    assert gh.calls == []


@pytest.mark.anyio
async def test_dispatch_dry_run_hides_input_values() -> None:
    result = await _with(
        RoutingGH(),
        dispatch_workflow,
        DispatchWorkflowInput(workflow="ci.yaml", ref="main", inputs={"k": "s3cret"}, dry_run=True),
    )
    assert result["data"]["input_names"] == ["k"]
    assert "s3cret" not in str(result)


@pytest.mark.anyio
async def test_dry_run_still_enforces_scope_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.config import get_settings

    monkeypatch.setenv("GH_PROJECT_SCOPE_LOCK", "true")
    get_settings.cache_clear()
    result = await _with(
        RoutingGH(),
        cancel_workflow_run,
        CancelWorkflowRunInput(owner="other-org", repo="other", run_id=1, dry_run=True),
    )
    assert result["ok"] is False


@pytest.mark.anyio
async def test_real_call_still_posts_without_dry_run() -> None:
    gh = RoutingGH()
    result = await _with(gh, cancel_workflow_run, CancelWorkflowRunInput(run_id=5))
    assert result["ok"] is True
    assert any(f"{REPO}/actions/runs/5/cancel" in a for call in gh.calls for a in call)


@pytest.mark.anyio
async def test_merge_dry_run_checks_preconditions_but_does_not_merge() -> None:
    sha = "d" * 40
    gh = RoutingGH({
        f"{REPO}/pulls/40": {"state": "open", "head": {"sha": sha}, "mergeable": True, "mergeable_state": "clean"},
        f"{REPO}/commits/{sha}/check-runs": {"check_runs": [{"name": "t", "status": "completed", "conclusion": "success"}]},
        f"{REPO}/commits/{sha}/status": {"statuses": []},
    })
    ok = await _with(gh, merge_pull_request, MergePullRequestInput(
        pull_number=40, expected_head_sha=sha, merge_method="squash", dry_run=True))
    assert ok["ok"] is True and ok["data"]["executed"] is False
    assert not any("merge" in a and "pulls/40/merge" in a for call in gh.calls for a in call)
    stale = await _with(gh, merge_pull_request, MergePullRequestInput(
        pull_number=40, expected_head_sha="e" * 40, merge_method="squash", dry_run=True))
    assert stale["ok"] is False
