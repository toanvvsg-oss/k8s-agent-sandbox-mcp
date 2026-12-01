"""Unit tests for config, path normalization, tar/base64 framing, claim states, and sessions."""

from __future__ import annotations

import base64
import io
import tarfile
from typing import Any

import pytest

from k8s_agent_sandbox_mcp.config import Settings
from k8s_agent_sandbox_mcp.k8s_backend import (
    TERMINAL_CLAIM_FAILURE_REASONS,
    ClaimSummary,
    SandboxHandle,
    SandboxNotFoundError,
    SandboxProvisionError,
    build_bash_command,
    build_tar_b64_payload,
    check_claim_ready_state,
    generate_claim_name,
    normalize_remote_path,
    validate_claim_name,
)
from k8s_agent_sandbox_mcp.session import SandboxSessionManager


# ---------------------------------------------------------------------------
# Config parsing tests
# ---------------------------------------------------------------------------


def test_settings_defaults_from_empty_env() -> None:
    cfg = Settings.from_env({})
    assert cfg.kubeconfig is None
    assert cfg.kube_context is None
    assert cfg.namespace == "default"
    assert cfg.warmpool == "python-sandbox-warmpool"
    assert cfg.container == "sandbox"
    assert cfg.workdir == "/workspace"
    assert cfg.auto_create is True
    assert cfg.cleanup_on_exit is True
    assert cfg.ready_timeout == 60
    assert cfg.exec_timeout == 120


def test_settings_overrides_from_env() -> None:
    cfg = Settings.from_env(
        {
            "KUBECONFIG": "/tmp/custom-kubeconfig",
            "KUBE_CONTEXT": "gke_proj_us-central1_cluster",
            "SANDBOX_NAMESPACE": "agent-sandboxes",
            "SANDBOX_WARMPOOL": "gvisor-pool",
            "SANDBOX_CONTAINER": "runner",
            "SANDBOX_WORKDIR": "/home/sandbox",
            "SANDBOX_AUTO_CREATE": "false",
            "SANDBOX_CLEANUP_ON_EXIT": "0",
            "SANDBOX_READY_TIMEOUT": "90",
            "SANDBOX_EXEC_TIMEOUT": "300",
        }
    )
    assert cfg.kubeconfig == "/tmp/custom-kubeconfig"
    assert cfg.kube_context == "gke_proj_us-central1_cluster"
    assert cfg.namespace == "agent-sandboxes"
    assert cfg.warmpool == "gvisor-pool"
    assert cfg.container == "runner"
    assert cfg.workdir == "/home/sandbox"
    assert cfg.auto_create is False
    assert cfg.cleanup_on_exit is False
    assert cfg.ready_timeout == 90
    assert cfg.exec_timeout == 300


def test_settings_empty_optional_env_normalizes_to_none() -> None:
    cfg = Settings.from_env({"KUBECONFIG": "   ", "KUBE_CONTEXT": ""})
    assert cfg.kubeconfig is None
    assert cfg.kube_context is None


@pytest.mark.parametrize(
    "env_override",
    [
        {"SANDBOX_AUTO_CREATE": "maybe"},
        {"SANDBOX_CLEANUP_ON_EXIT": "invalid"},
        {"SANDBOX_READY_TIMEOUT": "abc"},
        {"SANDBOX_READY_TIMEOUT": "0"},
        {"SANDBOX_EXEC_TIMEOUT": "-5"},
        {"SANDBOX_WORKDIR": "relative/path"},
    ],
)
def test_settings_invalid_values_raise(env_override: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Settings.from_env(env_override)


# ---------------------------------------------------------------------------
# Path normalization, claim naming & command builder tests
# ---------------------------------------------------------------------------


def test_normalize_remote_path() -> None:
    assert normalize_remote_path("script.py", "/workspace") == "/workspace/script.py"
    assert normalize_remote_path("sub/dir/../file.txt", "/workspace") == "/workspace/sub/file.txt"
    assert normalize_remote_path("/tmp/foo/../bar.bin", "/workspace") == "/tmp/bar.bin"
    assert normalize_remote_path("./a/b", "/home/app") == "/home/app/a/b"


@pytest.mark.parametrize("bad_path", ["", "   ", "foo\x00bar"])
def test_normalize_remote_path_rejects_invalid(bad_path: str) -> None:
    with pytest.raises(ValueError):
        normalize_remote_path(bad_path)


def test_claim_name_generation_and_validation() -> None:
    generated = generate_claim_name()
    assert generated.startswith("mcp-sandbox-")
    assert len(generated) == len("mcp-sandbox-") + 8
    assert validate_claim_name(generated) == generated

    with pytest.raises(ValueError):
        validate_claim_name("Invalid_Upper")
    with pytest.raises(ValueError):
        validate_claim_name("-leading-dash")
    with pytest.raises(ValueError):
        validate_claim_name("a" * 64)


def test_build_bash_command_quotes_cwd_and_env() -> None:
    argv = build_bash_command(
        "echo $GREETING",
        "/workspace/my dir",
        env={"GREETING": "hello 'world'"},
    )
    assert argv[:2] == ["/bin/bash", "-lc"]
    script = argv[2]
    assert "export GREETING='hello '\"'\"'world'\"'\"''" in script
    assert "cd -- '/workspace/my dir' || exit $?" in script
    assert script.endswith("echo $GREETING")


def test_build_bash_command_rejects_invalid_env_key() -> None:
    with pytest.raises(ValueError):
        build_bash_command("echo hi", "/workspace", env={"BAD;rm -rf /": "1"})


# ---------------------------------------------------------------------------
# Tar / base64 payload framing tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "payload", "mode"),
    [
        ("hello.py", b"print('hello world')\n", 0o755),
        ("empty.txt", b"", 0o644),
        ("binary.bin", bytes(range(256)) * 4, 0o644),
    ],
)
def test_build_tar_b64_payload_roundtrip(filename: str, payload: bytes, mode: int) -> None:
    b64_str, declared_len = build_tar_b64_payload(filename, payload, mode=mode, mtime=1700000000)

    # Exact ASCII byte length matches head -c "$1" framing requirement
    assert declared_len == len(b64_str)
    assert declared_len == len(b64_str.encode("ascii"))
    assert declared_len > 0

    raw_tar = base64.b64decode(b64_str)
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
        members = tf.getmembers()
        assert len(members) == 1
        member = members[0]
        assert member.name == filename
        assert member.size == len(payload)
        assert member.mode == mode
        assert member.mtime == 1700000000
        extracted = tf.extractfile(member)
        assert extracted is not None
        assert extracted.read() == payload


@pytest.mark.parametrize("bad_name", ["", ".", "..", "sub/file.txt", "a\x00b"])
def test_build_tar_b64_payload_rejects_bad_filename(bad_name: str) -> None:
    with pytest.raises(ValueError):
        build_tar_b64_payload(bad_name, b"data")


# ---------------------------------------------------------------------------
# Terminal SandboxClaim state detection tests
# ---------------------------------------------------------------------------


def test_check_claim_ready_state_ready() -> None:
    claim = {
        "metadata": {"name": "claim-1", "generation": 1},
        "status": {
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True",
                    "reason": "DependenciesReady",
                    "observedGeneration": 1,
                }
            ],
            "sandbox": {"name": "python-sandbox-warmpool-abcde"},
        },
    }
    assert check_claim_ready_state(claim) == (True, "python-sandbox-warmpool-abcde")


def test_check_claim_ready_state_pending_and_stale_generation() -> None:
    # Transient reason -> keep waiting
    pending = {
        "metadata": {"name": "claim-2", "generation": 1},
        "status": {
            "conditions": [
                {"type": "Ready", "status": "False", "reason": "AdoptionPending"}
            ]
        },
    }
    assert check_claim_ready_state(pending) == (False, None)

    # Ready=True without sandbox.name yet -> keep waiting
    no_sandbox = {
        "metadata": {"name": "claim-3", "generation": 1},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }
    assert check_claim_ready_state(no_sandbox) == (False, None)

    # Stale observedGeneration -> ignore until updated
    stale = {
        "metadata": {"name": "claim-4", "generation": 2},
        "status": {
            "conditions": [
                {
                    "type": "Ready",
                    "status": "False",
                    "reason": "WarmPoolNotFound",
                    "observedGeneration": 1,
                }
            ]
        },
    }
    assert check_claim_ready_state(stale) == (False, None)


@pytest.mark.parametrize("reason", sorted(TERMINAL_CLAIM_FAILURE_REASONS))
def test_check_claim_ready_state_terminal_reasons_raise(reason: str) -> None:
    claim = {
        "metadata": {"name": "bad-claim", "generation": 1},
        "status": {
            "conditions": [
                {
                    "type": "Ready",
                    "status": "False",
                    "reason": reason,
                    "message": f"failed because {reason}",
                    "observedGeneration": 1,
                }
            ]
        },
    }
    with pytest.raises(SandboxProvisionError, match=reason):
        check_claim_ready_state(claim)


# ---------------------------------------------------------------------------
# Session manager state & cleanup tests
# ---------------------------------------------------------------------------


class FakeBackend:
    """In-memory fake K8sSandboxBackend for deterministic session tests."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.deleted: list[tuple[str, str | None]] = []
        self.external: dict[str, SandboxHandle] = {}
        self._counter = 0

    def create_claim(
        self,
        *,
        session_id: str,
        name: str | None = None,
        warmpool: str | None = None,
        ttl_seconds: int | None = 3600,
        keep_alive: bool = False,
        namespace: str | None = None,
        ready_timeout: int | None = None,
    ) -> SandboxHandle:
        self._counter += 1
        claim_name = name or f"mcp-sandbox-0000000{self._counter}"
        handle = SandboxHandle(
            claim_name=claim_name,
            claim_uid=f"uid-{self._counter}",
            sandbox_name=f"warmpool-{self._counter}",
            pod_name=f"warmpool-{self._counter}",
            container_name="sandbox",
            namespace=namespace or "default",
            warmpool=warmpool or "python-sandbox-warmpool",
            launch_type="warm",
            workdir="/workspace",
            keep_alive=keep_alive,
            created_at="2026-12-01T00:00:00Z",
        )
        self.created.append(
            {
                "session_id": session_id,
                "claim_name": claim_name,
                "keep_alive": keep_alive,
                "ttl_seconds": ttl_seconds,
            }
        )
        return handle

    def resolve_existing_claim(
        self,
        claim_name: str,
        *,
        namespace: str | None = None,
    ) -> SandboxHandle:
        if claim_name not in self.external:
            raise SandboxNotFoundError(f"Not found: {claim_name}")
        return self.external[claim_name]

    def list_claims(
        self,
        *,
        namespace: str | None = None,
        label_selector: str | None = None,
    ) -> list[ClaimSummary]:
        return []

    def delete_claim(
        self,
        claim_name: str,
        *,
        namespace: str | None = None,
        claim_uid: str | None = None,
    ) -> bool:
        self.deleted.append((claim_name, claim_uid))
        return True


async def test_session_lazy_auto_create_and_reuse() -> None:
    backend = FakeBackend()
    mgr = SandboxSessionManager(Settings(auto_create=True), backend)  # type: ignore[arg-type]

    h1 = await mgr.resolve()
    h2 = await mgr.resolve()
    assert h1.claim_name == h2.claim_name
    assert len(backend.created) == 1
    assert mgr.active_claim == h1.claim_name
    assert h1.claim_name in mgr.owned_claims


async def test_session_auto_create_disabled_raises() -> None:
    backend = FakeBackend()
    mgr = SandboxSessionManager(Settings(auto_create=False), backend)  # type: ignore[arg-type]

    with pytest.raises(SandboxNotFoundError):
        await mgr.resolve()
    assert backend.created == []


async def test_session_cleanup_respects_keep_alive_and_external_claims() -> None:
    backend = FakeBackend()
    backend.external["external-claim"] = SandboxHandle(
        claim_name="external-claim",
        claim_uid="uid-ext",
        sandbox_name="ext-sb",
        pod_name="ext-sb",
        container_name="sandbox",
        namespace="default",
        warmpool="python-sandbox-warmpool",
        launch_type="warm",
        workdir="/workspace",
        keep_alive=True,
        created_at="2026-12-01T00:00:00Z",
    )
    mgr = SandboxSessionManager(Settings(cleanup_on_exit=True), backend)  # type: ignore[arg-type]

    ephemeral = await mgr.create_sandbox(name="ephemeral-1", keep_alive=False)
    persistent = await mgr.create_sandbox(name="persistent-1", keep_alive=True, set_active=False)
    ext = await mgr.resolve("external-claim")

    assert mgr.active_claim == ephemeral.claim_name
    assert ext.claim_name not in mgr.owned_claims

    cleaned = await mgr.cleanup_session()
    assert cleaned == ["ephemeral-1"]
    assert backend.deleted == [("ephemeral-1", ephemeral.claim_uid)]
    assert persistent.claim_name in mgr.owned_claims
    assert mgr.active_claim == "external-claim"


async def test_session_cleanup_disabled_preserves_all_claims() -> None:
    backend = FakeBackend()
    mgr = SandboxSessionManager(Settings(cleanup_on_exit=False), backend)  # type: ignore[arg-type]

    await mgr.create_sandbox(name="ephemeral-1", keep_alive=False)
    cleaned = await mgr.cleanup_session()
    assert cleaned == []
    assert backend.deleted == []


async def test_session_delete_updates_active_pointer() -> None:
    backend = FakeBackend()
    mgr = SandboxSessionManager(Settings(), backend)  # type: ignore[arg-type]

    c1 = await mgr.create_sandbox(name="first-claim")
    c2 = await mgr.create_sandbox(name="second-claim")
    assert mgr.active_claim == c2.claim_name

    res = await mgr.delete_sandbox()
    assert res == {
        "deleted": True,
        "claim_name": "second-claim",
        "active_sandbox": "first-claim",
    }
    assert backend.deleted == [("second-claim", c2.claim_uid)]

    res2 = await mgr.delete_sandbox("first-claim")
    assert res2 == {
        "deleted": True,
        "claim_name": "first-claim",
        "active_sandbox": None,
    }
    assert backend.deleted[-1] == ("first-claim", c1.claim_uid)
