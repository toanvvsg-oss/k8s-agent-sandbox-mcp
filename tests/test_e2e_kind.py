"""Live MCP stdio E2E test against kind-agent-sandbox-dev."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from k8s_agent_sandbox_mcp.config import Settings
from k8s_agent_sandbox_mcp.k8s_backend import K8sSandboxBackend, SandboxNotFoundError

REPO_ROOT = Path(__file__).resolve().parent.parent
KIND_CONTEXT = "kind-agent-sandbox-dev"


def _parse_tool_result(result: Any) -> dict[str, Any]:
    """Extract a JSON dict from an MCP CallToolResult across mcp 1.x/2.x."""
    is_error = getattr(result, "is_error", getattr(result, "isError", False))
    assert not is_error, f"MCP tool call returned error: {result.content}"
    structured = getattr(
        result,
        "structured_content",
        getattr(result, "structuredContent", None),
    )
    if isinstance(structured, dict):
        return structured
    assert result.content, "Expected non-empty tool content"
    first = result.content[0]
    text = getattr(first, "text", None)
    assert isinstance(text, str), f"Unexpected content item: {first!r}"
    data = json.loads(text)
    assert isinstance(data, dict)
    return data


def _claim_exists(backend: K8sSandboxBackend, claim_name: str) -> bool:
    try:
        backend._get_claim(claim_name, backend.settings.namespace)
        return True
    except SandboxNotFoundError:
        return False


async def _wait_for_claim_gone(
    backend: K8sSandboxBackend,
    claim_name: str,
    timeout_seconds: float = 15.0,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if not await asyncio.to_thread(_claim_exists, backend, claim_name):
            return True
        await asyncio.sleep(0.5)
    return not await asyncio.to_thread(_claim_exists, backend, claim_name)


@pytest.mark.asyncio
async def test_e2e_mcp_stdio_against_kind() -> None:
    """Full end-to-end verification over MCP stdio against kind-agent-sandbox-dev."""
    verifier_settings = Settings(
        kube_context=KIND_CONTEXT,
        namespace="default",
        warmpool="python-sandbox-warmpool",
    )
    verifier_backend = K8sSandboxBackend(verifier_settings)

    env = dict(os.environ)
    env.update(
        {
            "KUBE_CONTEXT": KIND_CONTEXT,
            "SANDBOX_NAMESPACE": "default",
            "SANDBOX_WARMPOOL": "python-sandbox-warmpool",
            "SANDBOX_AUTO_CREATE": "true",
            "SANDBOX_CLEANUP_ON_EXIT": "true",
            "SANDBOX_READY_TIMEOUT": "60",
            "SANDBOX_EXEC_TIMEOUT": "30",
        }
    )

    server_params = StdioServerParameters(
        command="uv",
        args=["run", "k8s-agent-sandbox-mcp"],
        cwd=str(REPO_ROOT),
        env=env,
    )

    tracked_claims: list[str] = []
    auto_claim_name: str | None = None

    try:
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                # Verify all expected tools are exposed
                tools_resp = await session.list_tools()
                tool_names = {tool.name for tool in tools_resp.tools}
                assert {
                    "sandbox_create",
                    "sandbox_list",
                    "sandbox_delete",
                    "sandbox_exec",
                    "sandbox_write_file",
                    "sandbox_read_file",
                    "sandbox_list_files",
                }.issubset(tool_names)

                # 1. Lazy auto-claim on sandbox_exec (no prior sandbox_create)
                exec_res = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_exec",
                        {
                            "command": (
                                "pwd && python3 --version && "
                                "test ! -e /var/run/secrets/kubernetes.io/serviceaccount/token && "
                                "echo NO_SA_TOKEN"
                            ),
                            "env": {"E2E_MARKER": "neon-ok"},
                        },
                    )
                )
                assert exec_res["exit_code"] == 0
                assert exec_res["timed_out"] is False
                assert "/workspace" in exec_res["stdout"]
                assert "Python 3.12" in exec_res["stdout"]
                assert "NO_SA_TOKEN" in exec_res["stdout"]
                auto_claim_name = exec_res["sandbox"]
                assert auto_claim_name.startswith("mcp-sandbox-")
                tracked_claims.append(auto_claim_name)
                assert await asyncio.to_thread(_claim_exists, verifier_backend, auto_claim_name)

                # 2. Write UTF-8 script + base64 binary file, execute script, read back & list
                py_script = (
                    "#!/usr/bin/env python3\n"
                    "import hashlib, pathlib\n"
                    "data = pathlib.Path('/workspace/data/blob.bin').read_bytes()\n"
                    "print(len(data), hashlib.sha256(data).hexdigest())\n"
                )
                write_text = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_write_file",
                        {
                            "path": "scripts/check_blob.py",
                            "content": py_script,
                            "encoding": "utf-8",
                            "executable": True,
                        },
                    )
                )
                assert write_text["path"] == "/workspace/scripts/check_blob.py"
                assert write_text["bytes_written"] == len(py_script.encode("utf-8"))
                assert write_text["mode"] == "0o755"

                raw_binary = bytes(range(256)) * 16  # 4096 bytes with NUL & non-UTF-8 bytes
                b64_binary = base64.b64encode(raw_binary).decode("ascii")
                write_bin = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_write_file",
                        {
                            "path": "data/blob.bin",
                            "content": b64_binary,
                            "encoding": "base64",
                        },
                    )
                )
                assert write_bin["path"] == "/workspace/data/blob.bin"
                assert write_bin["bytes_written"] == len(raw_binary)

                run_script = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_exec",
                        {"command": "/workspace/scripts/check_blob.py"},
                    )
                )
                assert run_script["exit_code"] == 0
                import hashlib

                expected_digest = hashlib.sha256(raw_binary).hexdigest()
                assert f"{len(raw_binary)} {expected_digest}" in run_script["stdout"]

                read_text = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_read_file",
                        {"path": "scripts/check_blob.py", "encoding": "utf-8"},
                    )
                )
                assert read_text["encoding"] == "utf-8"
                assert read_text["content"] == py_script

                read_bin = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_read_file",
                        {"path": "data/blob.bin", "encoding": "base64"},
                    )
                )
                assert read_bin["encoding"] == "base64"
                assert base64.b64decode(read_bin["content"]) == raw_binary

                # Also verify automatic binary fallback when encoding="utf-8" on raw bytes
                read_bin_fallback = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_read_file",
                        {"path": "data/blob.bin", "encoding": "utf-8"},
                    )
                )
                assert read_bin_fallback["encoding"] == "base64"
                assert read_bin_fallback.get("binary_fallback") is True
                assert base64.b64decode(read_bin_fallback["content"]) == raw_binary

                listed = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_list_files",
                        {"path": "/workspace", "max_depth": 3},
                    )
                )
                listed_paths = {entry["path"]: entry for entry in listed["entries"]}
                assert "/workspace/scripts/check_blob.py" in listed_paths
                assert listed_paths["/workspace/scripts/check_blob.py"]["type"] == "file"
                assert "/workspace/data/blob.bin" in listed_paths
                assert listed_paths["/workspace/data/blob.bin"]["size"] == len(raw_binary)

                # 3. Non-zero exit code capture and timeout_seconds enforcement
                nonzero = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_exec",
                        {"command": "echo oops >&2; exit 42"},
                    )
                )
                assert nonzero["exit_code"] == 42
                assert nonzero["timed_out"] is False
                assert "oops" in nonzero["stderr"]

                timed_out = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_exec",
                        {"command": "echo starting; sleep 10; echo done", "timeout_seconds": 2},
                    )
                )
                assert timed_out["timed_out"] is True
                assert timed_out["exit_code"] == -1
                assert "starting" in timed_out["stdout"]
                assert "done" not in timed_out["stdout"]

                # 4. Explicit sandbox_create, sandbox_list, and sandbox_delete
                created = _parse_tool_result(
                    await session.call_tool(
                        "sandbox_create",
                        {"ttl_seconds": 600, "keep_alive": False, "set_active": False},
                    )
                )
                explicit_claim = created["claim_name"]
                tracked_claims.append(explicit_claim)
                assert explicit_claim != auto_claim_name
                assert created["namespace"] == "default"
                assert created["pod_name"]

                sb_list = _parse_tool_result(
                    await session.call_tool("sandbox_list", {"all_in_namespace": False})
                )
                listed_claim_names = {item["claim_name"] for item in sb_list["sandboxes"]}
                assert auto_claim_name in listed_claim_names
                assert explicit_claim in listed_claim_names
                assert sb_list["active_sandbox"] == auto_claim_name

                deleted = _parse_tool_result(
                    await session.call_tool("sandbox_delete", {"sandbox": explicit_claim})
                )
                assert deleted["deleted"] is True
                assert deleted["claim_name"] == explicit_claim
                assert deleted["active_sandbox"] == auto_claim_name
                assert await _wait_for_claim_gone(verifier_backend, explicit_claim)

        # 5. After stdio_client exits, lifespan must automatically delete auto_claim_name
        assert auto_claim_name is not None
        gone = await _wait_for_claim_gone(verifier_backend, auto_claim_name, timeout_seconds=15.0)
        assert gone, f"Auto-created SandboxClaim '{auto_claim_name}' was not deleted on MCP exit!"
    finally:
        # Safety net so failed test runs never leak claims in the cluster
        for claim in tracked_claims:
            try:
                verifier_backend.delete_claim(claim, namespace="default")
            except Exception:
                pass
