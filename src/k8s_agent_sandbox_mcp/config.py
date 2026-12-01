"""Environment-based configuration for k8s-agent-sandbox-mcp."""

from __future__ import annotations

import os
from collections.abc import Mapping

from pydantic import BaseModel, Field, field_validator


_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _parse_bool(raw: str, env_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUTHY:
        return True
    if normalized in _FALSY:
        return False
    raise ValueError(
        f"Invalid boolean for {env_name}: {raw!r} "
        f"(expected one of {sorted(_TRUTHY | _FALSY)})"
    )


def _parse_int(raw: str, env_name: str) -> int:
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {env_name}: {raw!r}") from exc


def _opt_str(env: Mapping[str, str], key: str) -> str | None:
    val = env.get(key)
    if val is None:
        return None
    stripped = val.strip()
    return stripped if stripped else None


class Settings(BaseModel):
    """Runtime settings for the Kubernetes Agent Sandbox MCP server."""

    kubeconfig: str | None = Field(default=None)
    kube_context: str | None = Field(default=None)
    namespace: str = Field(default="default", min_length=1)
    warmpool: str = Field(default="python-sandbox-warmpool", min_length=1)
    container: str = Field(default="sandbox", min_length=1)
    workdir: str = Field(default="/workspace", min_length=1)
    auto_create: bool = Field(default=True)
    cleanup_on_exit: bool = Field(default=True)
    ready_timeout: int = Field(default=60, gt=0)
    exec_timeout: int = Field(default=120, gt=0)

    @field_validator("workdir")
    @classmethod
    def _validate_workdir(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError(f"SANDBOX_WORKDIR must be an absolute POSIX path, got {value!r}")
        if "\x00" in value:
            raise ValueError("SANDBOX_WORKDIR cannot contain NUL bytes")
        return value

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Load Settings from environment variables (defaults to ``os.environ``)."""
        source = os.environ if env is None else env

        data: dict[str, object] = {}

        kubeconfig = _opt_str(source, "KUBECONFIG")
        if kubeconfig is not None:
            data["kubeconfig"] = kubeconfig

        kube_context = _opt_str(source, "KUBE_CONTEXT")
        if kube_context is not None:
            data["kube_context"] = kube_context

        if (val := _opt_str(source, "SANDBOX_NAMESPACE")) is not None:
            data["namespace"] = val
        if (val := _opt_str(source, "SANDBOX_WARMPOOL")) is not None:
            data["warmpool"] = val
        if (val := _opt_str(source, "SANDBOX_CONTAINER")) is not None:
            data["container"] = val
        if (val := _opt_str(source, "SANDBOX_WORKDIR")) is not None:
            data["workdir"] = val

        if "SANDBOX_AUTO_CREATE" in source and source["SANDBOX_AUTO_CREATE"].strip():
            data["auto_create"] = _parse_bool(
                source["SANDBOX_AUTO_CREATE"], "SANDBOX_AUTO_CREATE"
            )
        if "SANDBOX_CLEANUP_ON_EXIT" in source and source["SANDBOX_CLEANUP_ON_EXIT"].strip():
            data["cleanup_on_exit"] = _parse_bool(
                source["SANDBOX_CLEANUP_ON_EXIT"], "SANDBOX_CLEANUP_ON_EXIT"
            )
        if "SANDBOX_READY_TIMEOUT" in source and source["SANDBOX_READY_TIMEOUT"].strip():
            data["ready_timeout"] = _parse_int(
                source["SANDBOX_READY_TIMEOUT"], "SANDBOX_READY_TIMEOUT"
            )
        if "SANDBOX_EXEC_TIMEOUT" in source and source["SANDBOX_EXEC_TIMEOUT"].strip():
            data["exec_timeout"] = _parse_int(
                source["SANDBOX_EXEC_TIMEOUT"], "SANDBOX_EXEC_TIMEOUT"
            )

        return cls.model_validate(data)
