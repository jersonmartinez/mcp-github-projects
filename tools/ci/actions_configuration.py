"""Safe, repository-scoped GitHub Actions configuration placeholders."""
from __future__ import annotations

import base64
import binascii
import re

from nacl.public import PublicKey, SealedBox
from pydantic import BaseModel, Field, field_validator

from clients.rest_client import GitHubRESTClient, RESTError
from core.access import resolve_repository
from core.error_handling import build_error_response, handle_tool_error
from core.factory import get_service_factory
from models.responses import ToolSuccess

_SETTING_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")


class _RepositoryTarget(BaseModel):
    """Optional repository overrides, subject to the global scope lock."""

    owner: str | None = Field(default=None, min_length=1, max_length=39, pattern=r"^[A-Za-z0-9-]+$")
    repo: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")


class EnsureRepositoryActionSecretPlaceholderInput(_RepositoryTarget):
    """Input for creating an empty repository Actions secret placeholder."""

    name: str = Field(
        min_length=1,
        max_length=100,
        description="Secret name to create as an empty placeholder; detected existing secrets are left unchanged.",
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _SETTING_NAME.fullmatch(value) or value.upper().startswith("GITHUB_"):
            raise ValueError("name must be a valid Actions secret name and cannot start with GITHUB_")
        return value.upper()


class EnsureRepositoryActionVariableInput(_RepositoryTarget):
    """Input for creating a repository Actions variable only when absent."""

    name: str = Field(
        min_length=1,
        max_length=100,
        description="Variable name. Existing variables are preserved, not updated.",
    )
    value: str = Field(
        min_length=1,
        max_length=48_000,
        description="Non-sensitive value. Never pass credentials; use a secret for sensitive data.",
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _SETTING_NAME.fullmatch(value) or value.upper().startswith("GITHUB_"):
            raise ValueError("name must be a valid Actions variable name and cannot start with GITHUB_")
        return value.upper()


async def _resource_exists(client: GitHubRESTClient, endpoint: str) -> bool:
    """Return whether one Actions configuration resource exists."""
    try:
        await client.request("GET", endpoint)
        return True
    except RESTError as exc:
        if exc.status_code == 404:
            return False
        raise


async def ensure_repository_action_secret_placeholder(
    params: EnsureRepositoryActionSecretPlaceholderInput,
) -> dict:
    """Create an empty Actions secret if missing, without reading its value.

    The empty payload is sealed to GitHub's repository public key. No secret
    value is accepted from the caller or included in logs or the response.
    GitHub exposes only an upsert for this write; the tool checks the exact
    name first and verifies that GitHub reports a create, but a concurrent
    writer can still race that check.
    """
    try:
        repository = resolve_repository(params.owner, params.repo)
        owner, repo = repository.split("/", maxsplit=1)
        endpoint = f"repos/{owner}/{repo}/actions/secrets"
        secret_endpoint = f"{endpoint}/{params.name}"
        client = GitHubRESTClient(token=await get_service_factory().token())
        if await _resource_exists(client, secret_endpoint):
            return ToolSuccess(
                data={
                    "repository": repository,
                    "name": params.name,
                    "created": False,
                    "status": "already_exists_unchanged",
                }
            ).model_dump()

        public_key = await client.request("GET", f"{endpoint}/public-key")
        try:
            key_bytes = base64.b64decode(public_key["key"], validate=True)
            ciphertext = SealedBox(PublicKey(key_bytes)).encrypt(b"")
        except (KeyError, TypeError, ValueError, binascii.Error) as exc:
            raise ValueError("GitHub returned an invalid Actions public key.") from exc

        write_result = await client.request(
            "PUT",
            secret_endpoint,
            json_body={
                "encrypted_value": base64.b64encode(ciphertext).decode("ascii"),
                "key_id": str(public_key["key_id"]),
            },
            include_status=True,
        )
        status_code = write_result.get("status_code") if isinstance(write_result, dict) else None
        if status_code != 201:
            return build_error_response(
                error_type="internal",
                message=(
                    "GitHub did not confirm creation of the empty secret placeholder "
                    f"(HTTP status {status_code}); the upsert endpoint may have replaced "
                    "a concurrently created secret value."
                ),
                suggestion=(
                    "Treat the named secret as potentially overwritten, rotate it if it "
                    "contained a real credential, and retry only after confirming no "
                    "concurrent administrator or automation writes the same name."
                ),
            )
        return ToolSuccess(
            data={
                "repository": repository,
                "name": params.name,
                "created": True,
                "status": "empty_placeholder",
            }
        ).model_dump()
    except SystemExit:
        return build_error_response(
            error_type="authentication",
            message="GitHub credentials are unavailable for this operation.",
            suggestion="Configure a GitHub token with repository Actions write permission.",
        )
    except Exception as exc:
        return handle_tool_error(exc, context="Create Actions secret placeholder failed")


async def ensure_repository_action_variable(
    params: EnsureRepositoryActionVariableInput,
) -> dict:
    """Create a repository Actions variable if missing; preserve existing values."""
    try:
        repository = resolve_repository(params.owner, params.repo)
        owner, repo = repository.split("/", maxsplit=1)
        endpoint = f"repos/{owner}/{repo}/actions/variables"
        variable_endpoint = f"{endpoint}/{params.name}"
        client = GitHubRESTClient(token=await get_service_factory().token())
        if await _resource_exists(client, variable_endpoint):
            return ToolSuccess(
                data={
                    "repository": repository,
                    "name": params.name,
                    "created": False,
                    "status": "already_exists_unchanged",
                }
            ).model_dump()

        await client.request(
            "POST",
            endpoint,
            json_body={"name": params.name, "value": params.value},
        )
        return ToolSuccess(
            data={
                "repository": repository,
                "name": params.name,
                "created": True,
                "status": "created",
            }
        ).model_dump()
    except SystemExit:
        return build_error_response(
            error_type="authentication",
            message="GitHub credentials are unavailable for this operation.",
            suggestion="Configure a GitHub token with repository Actions write permission.",
        )
    except Exception as exc:
        return handle_tool_error(exc, context="Create Actions variable failed")


ACTIONS_CONFIGURATION_TOOLS = [
    ensure_repository_action_secret_placeholder,
    ensure_repository_action_variable,
]

__all__ = [
    "ACTIONS_CONFIGURATION_TOOLS",
    "EnsureRepositoryActionSecretPlaceholderInput",
    "EnsureRepositoryActionVariableInput",
    "ensure_repository_action_secret_placeholder",
    "ensure_repository_action_variable",
]
