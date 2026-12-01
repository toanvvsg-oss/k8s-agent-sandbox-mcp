"""Filesystem MCP tools: binary-safe write, read, and directory listing."""

from __future__ import annotations

import base64
from typing import Any

import anyio

from k8s_agent_sandbox_mcp.session import SandboxSessionManager


def register_filesystem_tools(mcp: Any, manager: SandboxSessionManager) -> None:
    """Register sandbox filesystem tools on the MCP server."""

    @mcp.tool()
    async def sandbox_write_file(
        path: str,
        content: str,
        encoding: str = "utf-8",
        executable: bool = False,
        sandbox: str | None = None,
    ) -> dict[str, Any]:
        """Write text or base64-encoded binary content to a file inside the sandbox.

        Parent directories are created automatically. Relative paths resolve against
        SANDBOX_WORKDIR (default ``/workspace``).

        Args:
            path: Target file path (absolute or relative to SANDBOX_WORKDIR).
            content: File contents (UTF-8 string or base64 string when encoding='base64').
            encoding: ``"utf-8"`` (default) or ``"base64"`` for binary payloads.
            executable: When True, sets file mode to ``0o755`` instead of ``0o644``.
            sandbox: Optional SandboxClaim name (defaults to active sandbox).
        """
        enc = encoding.strip().lower()
        if enc in {"utf-8", "utf8"}:
            raw_bytes = content.encode("utf-8")
        elif enc == "base64":
            try:
                raw_bytes = base64.b64decode(content, validate=True)
            except Exception as exc:
                raise ValueError(f"Invalid base64 content: {exc}") from exc
        else:
            raise ValueError(
                f"Unsupported encoding {encoding!r}: expected 'utf-8' or 'base64'"
            )

        mode = 0o755 if executable else 0o644
        handle = await manager.resolve(sandbox)
        written = await anyio.to_thread.run_sync(
            lambda: manager.backend.write_file(
                pod_name=handle.pod_name,
                container_name=handle.container_name,
                remote_path=path,
                content=raw_bytes,
                mode=mode,
                workdir=handle.workdir,
                namespace=handle.namespace,
            )
        )
        return {
            "sandbox": handle.claim_name,
            **written,
        }

    @mcp.tool()
    async def sandbox_read_file(
        path: str,
        encoding: str = "utf-8",
        max_bytes: int = 1_048_576,
        sandbox: str | None = None,
    ) -> dict[str, Any]:
        """Read a file from the sandbox as UTF-8 text or base64-encoded bytes.

        If ``encoding="utf-8"`` is requested on non-UTF-8 binary data, falls back
        automatically to ``encoding="base64"`` with ``binary_fallback=True``.

        Args:
            path: Target file path (absolute or relative to SANDBOX_WORKDIR).
            encoding: ``"utf-8"`` (default) or ``"base64"``.
            max_bytes: Maximum file size in bytes to transfer (default 1 MiB).
            sandbox: Optional SandboxClaim name (defaults to active sandbox).
        """
        enc = encoding.strip().lower()
        if enc not in {"utf-8", "utf8", "base64"}:
            raise ValueError(
                f"Unsupported encoding {encoding!r}: expected 'utf-8' or 'base64'"
            )

        handle = await manager.resolve(sandbox)
        resolved_path, raw_bytes = await anyio.to_thread.run_sync(
            lambda: manager.backend.read_file(
                pod_name=handle.pod_name,
                container_name=handle.container_name,
                remote_path=path,
                max_bytes=max_bytes,
                workdir=handle.workdir,
                namespace=handle.namespace,
            )
        )

        if enc == "base64":
            return {
                "sandbox": handle.claim_name,
                "path": resolved_path,
                "encoding": "base64",
                "size_bytes": len(raw_bytes),
                "content": base64.b64encode(raw_bytes).decode("ascii"),
            }

        try:
            text = raw_bytes.decode("utf-8")
            return {
                "sandbox": handle.claim_name,
                "path": resolved_path,
                "encoding": "utf-8",
                "size_bytes": len(raw_bytes),
                "content": text,
            }
        except UnicodeDecodeError:
            return {
                "sandbox": handle.claim_name,
                "path": resolved_path,
                "encoding": "base64",
                "binary_fallback": True,
                "size_bytes": len(raw_bytes),
                "content": base64.b64encode(raw_bytes).decode("ascii"),
            }

    @mcp.tool()
    async def sandbox_list_files(
        path: str = "/workspace",
        max_depth: int = 2,
        sandbox: str | None = None,
    ) -> dict[str, Any]:
        """List files and directories inside the sandbox with type, size, and permissions.

        Args:
            path: Directory path to inspect (default ``/workspace``).
            max_depth: Maximum directory traversal depth (default 2).
            sandbox: Optional SandboxClaim name (defaults to active sandbox).
        """
        handle = await manager.resolve(sandbox)
        resolved_path, entries = await anyio.to_thread.run_sync(
            lambda: manager.backend.list_files(
                pod_name=handle.pod_name,
                container_name=handle.container_name,
                remote_path=path,
                max_depth=max_depth,
                workdir=handle.workdir,
                namespace=handle.namespace,
            )
        )
        return {
            "sandbox": handle.claim_name,
            "path": resolved_path,
            "max_depth": max_depth,
            "entries": entries,
        }
