"""Session manager for SandboxClaim tracking, lazy creation, and cleanup."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import anyio

from k8s_agent_sandbox_mcp.config import Settings
from k8s_agent_sandbox_mcp.k8s_backend import (
    SESSION_ID_LABEL,
    ClaimSummary,
    K8sSandboxBackend,
    SandboxHandle,
    SandboxNotFoundError,
)

logger = logging.getLogger(__name__)


class SandboxSessionManager:
    """Manages active SandboxClaims across an MCP server session."""

    def __init__(
        self,
        settings: Settings,
        backend: K8sSandboxBackend,
        *,
        session_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.backend = backend
        self.session_id = session_id or str(uuid.uuid4())
        self._sandboxes: dict[str, SandboxHandle] = {}
        self._owned_claims: set[str] = set()
        self._active_claim: str | None = None
        self._lock = asyncio.Lock()

    @property
    def active_claim(self) -> str | None:
        """Return the currently active SandboxClaim name, if any."""
        return self._active_claim

    @property
    def owned_claims(self) -> frozenset[str]:
        """Return names of SandboxClaims created during this MCP session."""
        return frozenset(self._owned_claims)

    async def create_sandbox(
        self,
        *,
        name: str | None = None,
        warmpool: str | None = None,
        ttl_seconds: int | None = 3600,
        keep_alive: bool = False,
        set_active: bool = True,
    ) -> SandboxHandle:
        """Claim a new sandbox from a warm pool and register it in this session."""
        handle = await anyio.to_thread.run_sync(
            lambda: self.backend.create_claim(
                session_id=self.session_id,
                name=name,
                warmpool=warmpool,
                ttl_seconds=ttl_seconds,
                keep_alive=keep_alive,
            )
        )
        async with self._lock:
            self._sandboxes[handle.claim_name] = handle
            self._owned_claims.add(handle.claim_name)
            if set_active or self._active_claim is None:
                self._active_claim = handle.claim_name
        return handle

    async def resolve(self, sandbox: str | None = None) -> SandboxHandle:
        """Resolve a target sandbox, lazily creating one if needed and enabled."""
        if sandbox is not None:
            async with self._lock:
                cached = self._sandboxes.get(sandbox)
            if cached is not None:
                return cached

            handle = await anyio.to_thread.run_sync(
                lambda: self.backend.resolve_existing_claim(sandbox)
            )
            async with self._lock:
                self._sandboxes[handle.claim_name] = handle
            return handle

        async with self._lock:
            if self._active_claim and self._active_claim in self._sandboxes:
                return self._sandboxes[self._active_claim]

            if not self.settings.auto_create:
                raise SandboxNotFoundError(
                    "No active sandbox. Call sandbox_create first or set "
                    "SANDBOX_AUTO_CREATE=true."
                )

            handle = await anyio.to_thread.run_sync(
                lambda: self.backend.create_claim(
                    session_id=self.session_id,
                    ttl_seconds=3600,
                    keep_alive=False,
                )
            )
            self._sandboxes[handle.claim_name] = handle
            self._owned_claims.add(handle.claim_name)
            self._active_claim = handle.claim_name
            return handle

    async def list_sandboxes(self, *, all_in_namespace: bool = False) -> list[dict[str, Any]]:
        """List session sandboxes or all SandboxClaims in the target namespace."""
        label_selector = (
            None if all_in_namespace else f"{SESSION_ID_LABEL}={self.session_id}"
        )
        summaries: list[ClaimSummary] = await anyio.to_thread.run_sync(
            lambda: self.backend.list_claims(
                namespace=self.settings.namespace,
                label_selector=label_selector,
            )
        )

        async with self._lock:
            active = self._active_claim
            owned = set(self._owned_claims)
            tracked = dict(self._sandboxes)

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in summaries:
            seen.add(item.claim_name)
            handle = tracked.get(item.claim_name)
            results.append(
                {
                    "claim_name": item.claim_name,
                    "sandbox_name": item.sandbox_name,
                    "pod_name": item.pod_name,
                    "namespace": item.namespace,
                    "ready": item.ready,
                    "reason": item.reason,
                    "launch_type": item.launch_type,
                    "created_at": item.created_at,
                    "age_seconds": item.age_seconds,
                    "active": item.claim_name == active,
                    "owned_by_session": item.claim_name in owned,
                    "keep_alive": handle.keep_alive if handle else None,
                }
            )

        # Include any referenced external sandboxes cached in session when listing session-only
        if not all_in_namespace:
            for claim_name, handle in tracked.items():
                if claim_name in seen:
                    continue
                results.append(
                    {
                        "claim_name": handle.claim_name,
                        "sandbox_name": handle.sandbox_name,
                        "pod_name": handle.pod_name,
                        "namespace": handle.namespace,
                        "ready": True,
                        "reason": None,
                        "launch_type": handle.launch_type,
                        "created_at": handle.created_at,
                        "age_seconds": None,
                        "active": handle.claim_name == active,
                        "owned_by_session": handle.claim_name in owned,
                        "keep_alive": handle.keep_alive,
                    }
                )

        return results

    async def delete_sandbox(self, sandbox: str | None = None) -> dict[str, Any]:
        """Delete a SandboxClaim and update the session's active sandbox pointer."""
        async with self._lock:
            target = sandbox or self._active_claim
            if not target:
                raise SandboxNotFoundError("No active sandbox to delete.")
            cached = self._sandboxes.get(target)
            claim_uid = cached.claim_uid if cached and cached.claim_uid else None

        deleted = await anyio.to_thread.run_sync(
            lambda: self.backend.delete_claim(
                target,
                namespace=self.settings.namespace,
                claim_uid=claim_uid,
            )
        )

        async with self._lock:
            self._sandboxes.pop(target, None)
            self._owned_claims.discard(target)
            if self._active_claim == target:
                remaining = list(self._sandboxes.keys())
                self._active_claim = remaining[-1] if remaining else None
            next_active = self._active_claim

        return {
            "deleted": deleted,
            "claim_name": target,
            "active_sandbox": next_active,
        }

    async def cleanup_session(self) -> list[str]:
        """Delete all non-keep_alive SandboxClaims created during this session."""
        if not self.settings.cleanup_on_exit:
            logger.info(
                "SANDBOX_CLEANUP_ON_EXIT is false; preserving session claims %s",
                sorted(self._owned_claims),
            )
            return []

        async with self._lock:
            to_delete: list[tuple[str, str | None]] = []
            for claim_name in list(self._owned_claims):
                handle = self._sandboxes.get(claim_name)
                if handle is not None and handle.keep_alive:
                    logger.info(
                        "Preserving keep_alive SandboxClaim '%s' on session exit",
                        claim_name,
                    )
                    continue
                claim_uid = handle.claim_uid if handle and handle.claim_uid else None
                to_delete.append((claim_name, claim_uid))

        deleted_names: list[str] = []
        for claim_name, claim_uid in to_delete:
            try:
                await anyio.to_thread.run_sync(
                    lambda cn=claim_name, uid=claim_uid: self.backend.delete_claim(
                        cn,
                        namespace=self.settings.namespace,
                        claim_uid=uid,
                    )
                )
                deleted_names.append(claim_name)
            except Exception as exc:
                logger.error(
                    "Failed to delete SandboxClaim '%s' during session cleanup: %s",
                    claim_name,
                    exc,
                )

        async with self._lock:
            for claim_name in deleted_names:
                self._sandboxes.pop(claim_name, None)
                self._owned_claims.discard(claim_name)
                if self._active_claim == claim_name:
                    self._active_claim = None
            if self._active_claim is None and self._sandboxes:
                self._active_claim = list(self._sandboxes.keys())[-1]

        if deleted_names:
            logger.info("Cleaned up session SandboxClaims: %s", deleted_names)
        return deleted_names
