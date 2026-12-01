"""Shell execution MCP tool backed by Kubernetes Pod Exec."""

from __future__ import annotations

from typing import Any

import anyio

from k8s_agent_sandbox_mcp.session import SandboxSessionManager


def register_shell_tools(mcp: Any, manager: SandboxSessionManager) -> None:
    """Register shell execution tools on the MCP server."""

    @mcp.tool()
    async def sandbox_exec(
        command: str,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        env: dict[str, str] | None = None,
        sandbox: str | None = None,
    ) -> dict[str, Any]:
        """Execute a bash command inside an isolated Kubernetes sandbox pod.

        Automatically claims a warm sandbox on first use when SANDBOX_AUTO_CREATE=true.

        Args:
            command: Shell command to run via ``/bin/bash -lc``.
            cwd: Working directory inside the sandbox (defaults to SANDBOX_WORKDIR).
            timeout_seconds: Max seconds to wait before aborting (defaults to SANDBOX_EXEC_TIMEOUT).
            env: Optional environment variables to export for this command.
            sandbox: Optional SandboxClaim name (defaults to active sandbox).
        """
        handle = await manager.resolve(sandbox)
        result = await anyio.to_thread.run_sync(
            lambda: manager.backend.exec_command(
                pod_name=handle.pod_name,
                container_name=handle.container_name,
                command=command,
                cwd=cwd,
                timeout_seconds=timeout_seconds,
                env=env,
                namespace=handle.namespace,
            )
        )
        return {
            "sandbox": handle.claim_name,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
