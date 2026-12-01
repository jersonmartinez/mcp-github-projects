"""Tests for safe repository-level Actions configuration placeholders."""
from __future__ import annotations

import base64
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from nacl.public import PrivateKey, SealedBox
from pydantic import ValidationError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GH_PROJECT_ORG_NAME", "jersonmartinez")
os.environ.setdefault("GH_PROJECT_REPO_NAME", "mcp-github-projects")
os.environ.setdefault("GH_PROJECT_PROJECT_NUMBER", "11")

import clients.rest_client as rest_client_module  # noqa: E402
from clients.rest_client import GitHubRESTClient, RESTError  # noqa: E402
from tools.ci.actions_configuration import (  # noqa: E402
    EnsureRepositoryActionSecretPlaceholderInput,
    EnsureRepositoryActionVariableInput,
    ensure_repository_action_secret_placeholder,
    ensure_repository_action_variable,
)


@pytest.fixture
def anyio_backend() -> str:
    """Use asyncio for async tool tests."""
    return "asyncio"


@pytest.mark.anyio
async def test_secret_placeholder_encrypts_empty_value_without_returning_ciphertext() -> None:
    """The API receives sealed empty bytes; neither ciphertext nor value is returned."""
    private_key = PrivateKey.generate()
    client = SimpleNamespace(
        request=AsyncMock(side_effect=[
            RESTError("not found", status_code=404),
            {
                "key": base64.b64encode(bytes(private_key.public_key)).decode("ascii"),
                "key_id": "test-key",
            },
            {"status_code": 201, "body": None},
        ])
    )
    factory = SimpleNamespace(token=AsyncMock(return_value="test-token"))

    with (
        patch("tools.ci.actions_configuration.GitHubRESTClient", return_value=client),
        patch("tools.ci.actions_configuration.get_service_factory", return_value=factory),
    ):
        result = await ensure_repository_action_secret_placeholder(
            EnsureRepositoryActionSecretPlaceholderInput(
                owner="jersonmartinez",
                repo="mcp-github-projects",
                name="GSC_SERVICE_ACCOUNT_JSON",
            )
        )

    assert result == {
        "ok": True,
        "data": {
            "repository": "jersonmartinez/mcp-github-projects",
            "name": "GSC_SERVICE_ACCOUNT_JSON",
            "created": True,
            "status": "empty_placeholder",
        },
    }
    put_call = client.request.await_args_list[2]
    assert put_call.kwargs["include_status"] is True
    encrypted = base64.b64decode(put_call.kwargs["json_body"]["encrypted_value"])
    assert SealedBox(private_key).decrypt(encrypted) == b""
    assert "encrypted_value" not in str(result)
    lookup_call = client.request.await_args_list[0]
    assert lookup_call.args == (
        "GET",
        "repos/jersonmartinez/mcp-github-projects/actions/secrets/GSC_SERVICE_ACCOUNT_JSON",
    )


@pytest.mark.anyio
async def test_secret_placeholder_reports_concurrent_upsert_race() -> None:
    """A non-201 upsert response is surfaced as a possible overwrite."""
    private_key = PrivateKey.generate()
    client = SimpleNamespace(
        request=AsyncMock(side_effect=[
            RESTError("not found", status_code=404),
            {
                "key": base64.b64encode(bytes(private_key.public_key)).decode("ascii"),
                "key_id": "test-key",
            },
            {"status_code": 204, "body": None},
        ])
    )
    factory = SimpleNamespace(token=AsyncMock(return_value="test-token"))

    with (
        patch("tools.ci.actions_configuration.GitHubRESTClient", return_value=client),
        patch("tools.ci.actions_configuration.get_service_factory", return_value=factory),
    ):
        result = await ensure_repository_action_secret_placeholder(
            EnsureRepositoryActionSecretPlaceholderInput(name="GSC_SERVICE_ACCOUNT_JSON")
        )

    assert result["ok"] is False
    assert result["error_type"] == "internal"
    assert "concurrently created secret" in result["message"]
    assert "encrypted_value" not in str(result)


@pytest.mark.anyio
async def test_existing_secret_placeholder_is_never_replaced() -> None:
    """An existing secret name short-circuits before encryption or mutation."""
    client = SimpleNamespace(
        request=AsyncMock(return_value={
            "name": "GSC_SERVICE_ACCOUNT_JSON",
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
        })
    )
    factory = SimpleNamespace(token=AsyncMock(return_value="test-token"))

    with (
        patch("tools.ci.actions_configuration.GitHubRESTClient", return_value=client),
        patch("tools.ci.actions_configuration.get_service_factory", return_value=factory),
    ):
        result = await ensure_repository_action_secret_placeholder(
            EnsureRepositoryActionSecretPlaceholderInput(name="gsc_service_account_json")
        )

    assert result["ok"] is True
    assert result["data"]["created"] is False
    assert result["data"]["status"] == "already_exists_unchanged"
    client.request.assert_awaited_once()
    assert client.request.await_args.args == (
        "GET",
        "repos/jersonmartinez/mcp-github-projects/actions/secrets/GSC_SERVICE_ACCOUNT_JSON",
    )


@pytest.mark.anyio
async def test_action_variable_is_created_without_echoing_its_value() -> None:
    """New variable values are written but not returned to the caller."""
    client = SimpleNamespace(
        request=AsyncMock(side_effect=[
            RESTError("not found", status_code=404),
            {"name": "GSC_SITE_PROPERTY", "value": "sc-domain:factib.com"},
        ])
    )
    factory = SimpleNamespace(token=AsyncMock(return_value="test-token"))

    with (
        patch("tools.ci.actions_configuration.GitHubRESTClient", return_value=client),
        patch("tools.ci.actions_configuration.get_service_factory", return_value=factory),
    ):
        result = await ensure_repository_action_variable(
            EnsureRepositoryActionVariableInput(
                name="GSC_SITE_PROPERTY",
                value="sc-domain:factib.com",
            )
        )

    assert result["ok"] is True
    assert result["data"]["created"] is True
    assert "value" not in result["data"]
    assert client.request.await_args_list[0].args == (
        "GET",
        "repos/jersonmartinez/mcp-github-projects/actions/variables/GSC_SITE_PROPERTY",
    )
    assert client.request.await_args_list[1].kwargs["json_body"] == {
        "name": "GSC_SITE_PROPERTY",
        "value": "sc-domain:factib.com",
    }


@pytest.mark.anyio
async def test_existing_action_variable_is_preserved() -> None:
    """Existing variables are not overwritten, and their values are not returned."""
    client = SimpleNamespace(
        request=AsyncMock(return_value={
            "name": "GSC_AUTO_SUBMIT",
            "value": "true",
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
        })
    )
    factory = SimpleNamespace(token=AsyncMock(return_value="test-token"))

    with (
        patch("tools.ci.actions_configuration.GitHubRESTClient", return_value=client),
        patch("tools.ci.actions_configuration.get_service_factory", return_value=factory),
    ):
        result = await ensure_repository_action_variable(
            EnsureRepositoryActionVariableInput(name="GSC_AUTO_SUBMIT", value="false")
        )

    assert result["ok"] is True
    assert result["data"]["created"] is False
    assert result["data"]["status"] == "already_exists_unchanged"
    assert "value" not in str(result)
    client.request.assert_awaited_once()


def test_action_config_names_reject_reserved_github_prefix() -> None:
    """Callers cannot create names reserved by GitHub."""
    with pytest.raises(ValidationError):
        EnsureRepositoryActionSecretPlaceholderInput(name="GITHUB_TOKEN")
    with pytest.raises(ValidationError):
        EnsureRepositoryActionVariableInput(name="GITHUB_ENV", value="x")


@pytest.mark.anyio
async def test_rest_client_include_status_returns_status_and_decoded_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """The REST client exposes successful status codes only when requested."""

    class Response:
        status_code = 201
        headers: dict[str, str] = {}
        content = b""
        reason_phrase = "Created"
        text = ""

        def json(self) -> None:
            raise ValueError("no JSON body")

    class Client:
        async def request(self, *_args: object, **_kwargs: object) -> Response:
            return Response()

    class Breaker:
        def before_call(self) -> None:
            pass

        def record_success(self) -> None:
            pass

        def record_failure(self) -> None:
            pass

    monkeypatch.setattr(rest_client_module, "_shared_client", lambda _token, _timeout: Client())
    monkeypatch.setattr(rest_client_module, "github_circuit_breaker", lambda _token: Breaker())

    result = await GitHubRESTClient(token="test-token").request(
        "PUT",
        "/repos/example/actions/secrets/EXAMPLE",
        include_status=True,
    )

    assert result == {"status_code": 201, "body": None}
