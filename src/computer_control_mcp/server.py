"""MCP server entrypoint and lifespan management for computer-control-mcp."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]

from computer_control_mcp.capabilities import register_all_capabilities
from computer_control_mcp.config import Settings
from computer_control_mcp.k8s_backend import K8sSandboxBackend
from computer_control_mcp.session import SandboxSessionManager

logger = logging.getLogger(__name__)

_SERVER_INSTRUCTIONS = (
    "Orchestrates isolated, disposable Kubernetes Agent Sandbox Pods. "
    "Commands and files execute inside the sandbox container without host credentials. "
    "Calling sandbox_exec or filesystem tools automatically claims a warm sandbox if none is active."
)


def configure_logging(level: str | None = None) -> None:
    """Configure all Python logging strictly to stderr so stdout stays pure JSON-RPC."""
    log_level_name = (level or os.environ.get("MCP_LOG_LEVEL") or "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(log_level)

    # Reduce noisy HTTP/urllib3 chatter while keeping everything on stderr
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("kubernetes").setLevel(logging.WARNING)


def create_server(
    *,
    settings: Settings | None = None,
    backend: K8sSandboxBackend | None = None,
) -> tuple[FastMCP, SandboxSessionManager]:
    """Build the configured MCP server and its SandboxSessionManager."""
    cfg = settings or Settings.from_env()
    k8s_backend = backend or K8sSandboxBackend(cfg)
    manager = SandboxSessionManager(cfg, k8s_backend)

    @asynccontextmanager
    async def lifespan(_app: Any) -> AsyncIterator[SandboxSessionManager]:
        logger.info(
            "Starting computer-control-mcp session=%s namespace=%s warmpool=%s",
            manager.session_id,
            cfg.namespace,
            cfg.warmpool,
        )
        try:
            yield manager
        finally:
            logger.info("Shutting down computer-control-mcp session=%s", manager.session_id)
            with anyio.CancelScope(shield=True):
                await manager.cleanup_session()

    mcp = FastMCP(
        name="computer-control-mcp",
        instructions=_SERVER_INSTRUCTIONS,
        lifespan=lifespan,
    )
    register_all_capabilities(mcp, manager)
    return mcp, manager


def main() -> None:
    """CLI entrypoint running computer-control-mcp over stdio."""
    configure_logging()
    mcp, _ = create_server()
    mcp.run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
