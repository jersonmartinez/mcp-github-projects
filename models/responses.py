"""Pydantic models for MCP tool response envelopes.

All tool responses conform to either ToolSuccess or ToolError structure,
providing a consistent interface for the MCP client.
"""

from pydantic import BaseModel, Field


class ToolSuccess(BaseModel):
    """Successful tool response envelope.

    Contains the operation result data in a consistent format.
    """

    ok: bool = Field(default=True, description="Always True for success responses")
    data: dict | list = Field(description="Operation result data")


class ToolError(BaseModel):
    """Error tool response envelope.

    Contains structured error information with actionable suggestions.
    """

    ok: bool = Field(default=False, description="Always False for error responses")
    error_type: str = Field(
        description=(
            "Error classification: authentication, validation, "
            "not_found, rate_limit, or internal"
        )
    )
    message: str = Field(description="Human-readable error description")
    suggestion: str = Field(description="Actionable resolution suggestion")
    request_id: str | None = Field(
        default=None,
        description="GitHub API request ID when available for support escalation",
    )
    correlation_id: str | None = Field(
        default=None,
        description=(
            "Local ID of this tool call; the same ID tags every stderr log line "
            "of the call, so it can be quoted when reporting a failure"
        ),
    )
    retryable: bool | None = Field(
        default=None,
        description="True when retrying the same call may succeed (transient fault)",
    )
    timeout_seconds: int | None = Field(
        default=None,
        description="Configured timeout that was exceeded, for timeout errors",
    )
    upstream: str | None = Field(
        default=None,
        description="Failing upstream component (e.g. 'github_cli') when known",
    )
    endpoint: str | None = Field(
        default=None,
        description="Redacted gh command that failed, for transient CLI errors",
    )
    attempts: int | None = Field(
        default=None,
        description="How many attempts were made before the error was returned",
    )
    code: str | None = Field(
        default=None,
        description="Stable machine-readable error code for automation",
    )
    remediation: str | None = Field(
        default=None,
        description="Exact remediation steps when they differ from or refine suggestion",
    )
    config_path: str | None = Field(
        default=None,
        description="Configuration source path relevant to the error, when applicable",
    )
    config_key: str | None = Field(
        default=None,
        description="Configuration variable relevant to the error, when applicable",
    )
    effective_value: str | int | float | bool | list[str] | None = Field(
        default=None,
        description="Secret-free effective value that caused or contextualizes the error",
    )
    expected_value: str | int | float | bool | list[str] | None = Field(
        default=None,
        description="Secret-free expected or allowable value, when useful",
    )
    requires_reload: bool | None = Field(
        default=None,
        description="True when reload_config can apply the needed configuration change",
    )
    requires_restart: bool | None = Field(
        default=None,
        description="True when the process must be restarted for the needed configuration change",
    )
    details: dict | None = Field(
        default=None,
        description="Additional secret-free structured context such as validation blockers",
    )
