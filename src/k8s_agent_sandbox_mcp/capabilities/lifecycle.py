"""Sandbox lifecycle MCP tools: create, list, and delete SandboxClaims."""

from __future__ import annotations

from typing import Any

from k8s_agent_sandbox_mcp.session import SandboxSessionManager


def register_lifecycle_tools(mcp: Any, manager: SandboxSessionManager) -> None:
    """Register sandbox lifecycle tools on the MCP server."""

    @mcp.tool()
    async def sandbox_create(
        name: str | None = None,
        warmpool: str | None = None,
        ttl_seconds: int | None = 3600,
        keep_alive: bool = False,
        set_active: bool = True,
    ) -> dict[str, Any]:
        """Claim an isolated Kubernetes sandbox from a warm pool and wait until Ready.

        Args:
            name: Optional DNS-1123 SandboxClaim name (auto-generated if omitted).
            warmpool: Optional SandboxWarmPool name (defaults to SANDBOX_WARMPOOL).
            ttl_seconds: Optional claim lifetime in seconds before automatic deletion.
            keep_alive: If True, keep the claim running after this MCP session ends.
            set_active: If True, set the created sandbox as the session's active default.
        """
        handle = await manager.create_sandbox(
            name=name,
            warmpool=warmpool,
            ttl_seconds=ttl_seconds,
            keep_alive=keep_alive,
            set_active=set_active,
        )
        return {
            "claim_name": handle.claim_name,
            "sandbox_name": handle.sandbox_name,
            "pod_name": handle.pod_name,
            "namespace": handle.namespace,
            "launch_type": handle.launch_type,
            "workdir": handle.workdir,
            "keep_alive": handle.keep_alive,
        }

    @mcp.tool()
    async def sandbox_list(all_in_namespace: bool = False) -> dict[str, Any]:
        """List active sandboxes in this session or all SandboxClaims in the namespace.

        Args:
            all_in_namespace: When True, include all SandboxClaims in SANDBOX_NAMESPACE.
        """
        sandboxes = await manager.list_sandboxes(all_in_namespace=all_in_namespace)
        return {
            "active_sandbox": manager.active_claim,
            "namespace": manager.settings.namespace,
            "sandboxes": sandboxes,
        }

    @mcp.tool()
    async def sandbox_delete(sandbox: str | None = None) -> dict[str, Any]:
        """Delete a SandboxClaim and release its backing Sandbox Pod.

        Args:
            sandbox: Target SandboxClaim name (defaults to the session's active sandbox).
        """
        return await manager.delete_sandbox(sandbox=sandbox)
