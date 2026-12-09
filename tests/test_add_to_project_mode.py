"""Issue and epic creation in other repositories must not touch the configured board."""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clients.gh_cli_client import CommandResult  # noqa: E402
from core.access import should_add_to_project  # noqa: E402
from core.config import get_settings  # noqa: E402
from tools.issues.create_item import create_project_item  # noqa: E402
from tools.workflows import CreateEpicInput, create_epic  # noqa: E402


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def configured_target(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GH_PROJECT_ORG_NAME", "home-org")
    monkeypatch.setenv("GH_PROJECT_REPO_NAME", "home-repo")
    monkeypatch.setenv("GH_PROJECT_PROJECT_NUMBER", "7")
    monkeypatch.delenv("GH_PROJECT_SCOPE_LOCK", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_default_is_board_only_for_configured_repo() -> None:
    assert should_add_to_project(None, "home-org/home-repo") is True
    assert should_add_to_project(None, "Home-Org/Home-Repo") is True
    assert should_add_to_project(None, "other/public-repo") is False
    assert should_add_to_project(True, "other/public-repo") is True
    assert should_add_to_project(False, "home-org/home-repo") is False


def _run_mock():
    counter = {"n": 40}

    async def _run(argv, *a, **k):
        if "create" in argv:
            counter["n"] += 1
            return CommandResult(stdout=f"https://github.com/other/public-repo/issues/{counter['n']}\n", stderr="", return_code=0)
        if "api" in argv:
            return CommandResult(stdout="NODE", stderr="", return_code=0)
        return CommandResult(stdout="", stderr="", return_code=0)

    return AsyncMock(side_effect=_run)


BOARD_PATCHES = (
    "services.discovery_service.DiscoveryService.get_cached_or_discover",
    "services.project_service.ProjectService.add_item",
)


@pytest.mark.anyio
async def test_create_project_item_in_other_repo_skips_board() -> None:
    run = _run_mock()
    boom = AsyncMock(side_effect=AssertionError("board must not be contacted"))
    with patch("core.auth.resolve_token", new=AsyncMock(return_value="tok")), \
            patch("clients.gh_cli_client.GHCLIClient.run", new=run), \
            patch(BOARD_PATCHES[0], new=boom), patch(BOARD_PATCHES[1], new=boom):
        result = await create_project_item(title="T", body="B", owner="other", repo="public-repo")
    assert result["ok"] is True
    assert result["data"]["added_to_project"] is False
    assert result["data"]["issue_number"] == 41
    assert "other/public-repo" in " ".join(run.await_args_list[0].args[0])
    boom.assert_not_called()


@pytest.mark.anyio
async def test_board_fields_without_board_are_rejected_before_creation() -> None:
    run = _run_mock()
    with patch("core.auth.resolve_token", new=AsyncMock(return_value="tok")), \
            patch("clients.gh_cli_client.GHCLIClient.run", new=run):
        result = await create_project_item(title="T", owner="other", repo="public-repo", priority="High")
    assert result["ok"] is False and result["error_type"] == "validation"
    run.assert_not_called()


@pytest.mark.anyio
async def test_scope_lock_still_blocks_other_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_PROJECT_SCOPE_LOCK", "true")
    get_settings.cache_clear()
    run = _run_mock()
    with patch("core.auth.resolve_token", new=AsyncMock(return_value="tok")), \
            patch("clients.gh_cli_client.GHCLIClient.run", new=run):
        with pytest.raises(Exception):
            await create_project_item(title="T", owner="other", repo="public-repo")
    run.assert_not_called()


@pytest.mark.anyio
async def test_create_epic_in_other_repo_skips_board_and_links_subs() -> None:
    run = _run_mock()
    boom = AsyncMock(side_effect=AssertionError("board must not be contacted"))
    with patch("core.auth.resolve_token", new=AsyncMock(return_value="tok")), \
            patch("clients.gh_cli_client.GHCLIClient.run", new=run), \
            patch("clients.gh_cli_client.GHCLIClient.api_graphql", new=AsyncMock(return_value={})), \
            patch(BOARD_PATCHES[0], new=boom), patch(BOARD_PATCHES[1], new=boom):
        result = await create_epic(CreateEpicInput(
            title="Epic", body="b", sub_tasks=["a"], owner="other", repo="public-repo"))
    assert result["ok"] is True
    assert result["data"]["parent_issue"] == 41
    assert result["data"]["sub_issues_count"] == 1
    boom.assert_not_called()
    assert all("other/public-repo" in " ".join(c.args[0]) for c in run.await_args_list if "create" in c.args[0])


@pytest.mark.anyio
async def test_create_epic_status_without_board_is_rejected() -> None:
    run = _run_mock()
    with patch("core.auth.resolve_token", new=AsyncMock(return_value="tok")), \
            patch("clients.gh_cli_client.GHCLIClient.run", new=run):
        result = await create_epic(CreateEpicInput(
            title="E", body="b", owner="other", repo="public-repo", status="Todo"))
    assert result["ok"] is False
    run.assert_not_called()
