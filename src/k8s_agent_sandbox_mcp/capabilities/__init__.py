"""Pluggable capability registry for k8s-agent-sandbox-mcp.

Future computer-use capability modules (e.g., ``gui.py`` for Xvfb/VNC + xdotool
or ``browser.py`` for Playwright) register here using the same
``SandboxSessionManager`` and ``K8sSandboxBackend`` transport.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from k8s_agent_sandbox_mcp.capabilities.filesystem import register_filesystem_tools
from k8s_agent_sandbox_mcp.capabilities.lifecycle import register_lifecycle_tools
from k8s_agent_sandbox_mcp.capabilities.shell import register_shell_tools
from k8s_agent_sandbox_mcp.session import SandboxSessionManager

CapabilityRegistrar = Callable[[Any, SandboxSessionManager], None]

DEFAULT_CAPABILITIES: tuple[CapabilityRegistrar, ...] = (
    register_lifecycle_tools,
    register_shell_tools,
    register_filesystem_tools,
)


def register_all_capabilities(
    mcp: Any,
    manager: SandboxSessionManager,
    *,
    extra_capabilities: tuple[CapabilityRegistrar, ...] = (),
) -> None:
    """Register all built-in and optional capability modules onto the MCP server."""
    for registrar in (*DEFAULT_CAPABILITIES, *extra_capabilities):
        registrar(mcp, manager)
