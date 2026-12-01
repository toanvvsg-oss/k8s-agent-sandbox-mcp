"""Kubernetes backend for Agent Sandbox lifecycle, exec, and binary-safe file transfer."""

from __future__ import annotations

import base64
import io
import logging
import posixpath
import re
import secrets
import shlex
import tarfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from kubernetes import client, config, watch
from kubernetes.client.rest import ApiException
from kubernetes.stream import stream

from k8s_agent_sandbox_mcp.config import Settings

logger = logging.getLogger(__name__)

# Agent Sandbox v1beta1 CRD coordinates
CLAIM_GROUP = "extensions.agents.x-k8s.io"
CLAIM_VERSION = "v1beta1"
CLAIM_PLURAL = "sandboxclaims"

SANDBOX_GROUP = "agents.x-k8s.io"
SANDBOX_VERSION = "v1beta1"
SANDBOX_PLURAL = "sandboxes"

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "k8s-agent-sandbox-mcp"
SESSION_ID_LABEL = "sandbox.mcp/session-id"

POD_NAME_ANNOTATION = "agents.x-k8s.io/pod-name"
LAUNCH_TYPE_LABEL = "agents.x-k8s.io/launch-type"
SANDBOX_NAME_ANNOTATION = "agents.x-k8s.io/sandbox-name"

TERMINAL_CLAIM_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "TemplateNotFound",
        "WarmPoolNotFound",
        "InvalidMetadata",
        "EnvVarsInjectionRejected",
        "VolumeClaimTemplatesError",
        "ClaimExpired",
        "SandboxExpired",
        "InvalidConfiguration",
        "PodFailed",
        "PodSucceeded",
    }
)

TAR_CHUNK_SIZE = 32 * 1024  # 32 KiB chunks for WSClient stdin writes
_DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_WRITE_FILE_SH = 'mkdir -p "$2" && head -c "$1" | base64 -d | tar -xf - -C "$2"'
_READ_FILE_SH = (
    'if [ ! -e "$1" ]; then exit 44; fi; '
    'if [ -d "$1" ]; then exit 46; fi; '
    'sz=$(wc -c < "$1"); '
    'if [ "$sz" -gt "$2" ]; then echo "$sz" >&2; exit 45; fi; '
    'base64 "$1"'
)
_LIST_FILES_SH = (
    'if [ ! -e "$1" ]; then exit 44; fi; '
    'find "$1" -maxdepth "$2" -printf \'%y\\t%s\\t%M\\t%p\\0\''
)

_FIND_TYPE_MAP = {
    "f": "file",
    "d": "directory",
    "l": "symlink",
    "b": "block",
    "c": "char",
    "p": "fifo",
    "s": "socket",
}


class SandboxError(Exception):
    """Base exception for sandbox backend errors."""


class SandboxProvisionError(SandboxError):
    """Raised when a SandboxClaim fails to provision or times out."""


class SandboxNotFoundError(SandboxError):
    """Raised when a SandboxClaim or Sandbox cannot be found."""


class SandboxFileError(SandboxError):
    """Raised when a sandbox filesystem operation fails."""


class SandboxFileNotFoundError(SandboxFileError):
    """Raised when a target path does not exist inside the sandbox."""


class SandboxIsDirectoryError(SandboxFileError):
    """Raised when a file read targets a directory."""


class SandboxFileTooLargeError(SandboxFileError):
    """Raised when a file exceeds the requested maximum byte size."""


@dataclass(slots=True)
class SandboxHandle:
    """Resolved runtime reference to an active Kubernetes SandboxClaim."""

    claim_name: str
    claim_uid: str
    sandbox_name: str
    pod_name: str
    container_name: str
    namespace: str
    warmpool: str
    launch_type: str
    workdir: str
    keep_alive: bool
    created_at: str


@dataclass(slots=True)
class ExecResult:
    """Result of executing a command inside a sandbox container."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass(slots=True)
class ClaimSummary:
    """Summary of a SandboxClaim in Kubernetes."""

    claim_name: str
    sandbox_name: str | None
    pod_name: str | None
    namespace: str
    ready: bool
    reason: str | None
    launch_type: str | None
    created_at: str | None
    age_seconds: int | None
    managed_by: str | None
    session_id: str | None


def generate_claim_name(prefix: str = "mcp-sandbox") -> str:
    """Generate a valid DNS-1123 SandboxClaim name: ``mcp-sandbox-<8-char-hex>``."""
    return f"{prefix}-{secrets.token_hex(4)}"


def validate_claim_name(name: str) -> str:
    """Validate that a SandboxClaim name conforms to DNS-1123 label rules."""
    if not _DNS_LABEL_RE.match(name):
        raise ValueError(
            f"Invalid SandboxClaim name {name!r}: must match RFC 1123 DNS label "
            "(lowercase alphanumeric and '-', 1-63 chars, start/end alphanumeric)"
        )
    return name


def normalize_remote_path(remote_path: str, workdir: str = "/workspace") -> str:
    """Resolve a remote POSIX path relative to ``workdir`` and normalize it."""
    if not remote_path or not remote_path.strip():
        raise ValueError("Remote path cannot be empty")
    if "\x00" in remote_path:
        raise ValueError("Remote path cannot contain NUL bytes")
    if posixpath.isabs(remote_path):
        return posixpath.normpath(remote_path)
    return posixpath.normpath(posixpath.join(workdir, remote_path))


def build_tar_b64_payload(
    filename: str,
    content: bytes,
    *,
    mode: int = 0o644,
    mtime: int | None = None,
) -> tuple[str, int]:
    """Build an in-memory tar archive containing one file and return ``(b64_str, len)``."""
    if not filename or filename in {".", ".."} or "/" in filename or "\x00" in filename:
        raise ValueError(f"Invalid archive member filename: {filename!r}")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        info = tarfile.TarInfo(name=filename)
        info.size = len(content)
        info.mode = mode
        info.mtime = int(time.time()) if mtime is None else int(mtime)
        tf.addfile(info, io.BytesIO(content))

    b64_payload = base64.b64encode(buf.getvalue()).decode("ascii")
    return b64_payload, len(b64_payload)


def check_claim_ready_state(claim_obj: dict[str, Any]) -> tuple[bool, str | None]:
    """Inspect a SandboxClaim object for Ready state or terminal failure.

    Returns ``(True, sandbox_name)`` when Ready and bound, ``(False, None)``
    while still pending, or raises :class:`SandboxProvisionError` on terminal
    failure reasons.
    """
    metadata = claim_obj.get("metadata") or {}
    claim_name = metadata.get("name", "<unknown>")
    generation = metadata.get("generation")
    status = claim_obj.get("status") or {}
    conditions = status.get("conditions") or []

    ready_cond: dict[str, Any] | None = None
    for cond in conditions:
        if isinstance(cond, dict) and cond.get("type") == "Ready":
            ready_cond = cond
            break

    if ready_cond is None:
        return False, None

    obs_gen = ready_cond.get("observedGeneration")
    if generation is not None and obs_gen is not None and obs_gen < generation:
        return False, None

    cond_status = ready_cond.get("status")
    reason = ready_cond.get("reason")
    message = ready_cond.get("message") or ""

    if cond_status == "True":
        sandbox_info = status.get("sandbox") or {}
        sandbox_name = sandbox_info.get("name")
        if sandbox_name:
            return True, str(sandbox_name)
        return False, None

    if cond_status == "False" and reason in TERMINAL_CLAIM_FAILURE_REASONS:
        detail = f": {message}" if message else ""
        raise SandboxProvisionError(
            f"SandboxClaim '{claim_name}' failed with terminal reason '{reason}'{detail}"
        )

    return False, None


def build_bash_command(
    command: str,
    cwd: str,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Construct the ``/bin/bash -lc`` command list with safe env exports and cwd."""
    lines: list[str] = []
    if env:
        for key, value in env.items():
            if not _ENV_KEY_RE.match(key):
                raise ValueError(f"Invalid environment variable name: {key!r}")
            lines.append(f"export {key}={shlex.quote(str(value))}")
    lines.append(f"cd -- {shlex.quote(cwd)} || exit $?")
    lines.append(command)
    return ["/bin/bash", "-lc", "\n".join(lines)]


def _parse_age_seconds(timestamp_str: str | None) -> int | None:
    if not timestamp_str:
        return None
    try:
        parsed = datetime.fromisoformat(timestamp_str.replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - parsed
        return max(0, int(delta.total_seconds()))
    except ValueError:
        return None


def _extract_ws_exit_code(ws: Any) -> int:
    """Safely extract the process exit code from a closed kubernetes WSClient."""
    try:
        rc = ws.returncode
        return int(rc) if rc is not None else 0
    except (TypeError, KeyError, ValueError) as exc:
        logger.warning("Could not parse WSClient returncode (%s); defaulting to -1", exc)
        return -1


class K8sSandboxBackend:
    """Synchronous Kubernetes backend for Agent Sandbox claims and pod exec."""

    def __init__(
        self,
        settings: Settings,
        *,
        custom_api: client.CustomObjectsApi | None = None,
        core_v1: client.CoreV1Api | None = None,
    ) -> None:
        self.settings = settings
        self._custom_api = custom_api
        self._core_v1 = core_v1
        self._config_loaded = custom_api is not None and core_v1 is not None

    def _ensure_clients(self) -> tuple[client.CustomObjectsApi, client.CoreV1Api]:
        if not self._config_loaded:
            self._load_k8s_config()
            self._config_loaded = True
        if self._custom_api is None:
            self._custom_api = client.CustomObjectsApi()
        if self._core_v1 is None:
            self._core_v1 = client.CoreV1Api()
        return self._custom_api, self._core_v1

    def _load_k8s_config(self) -> None:
        if self.settings.kubeconfig or self.settings.kube_context:
            logger.debug(
                "Loading kubeconfig=%s context=%s",
                self.settings.kubeconfig,
                self.settings.kube_context,
            )
            config.load_kube_config(
                config_file=self.settings.kubeconfig,
                context=self.settings.kube_context,
            )
            return

        try:
            config.load_incluster_config()
            logger.debug("Loaded in-cluster Kubernetes configuration")
        except config.ConfigException:
            config.load_kube_config()
            logger.debug("Loaded default kubeconfig")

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
        """Create a SandboxClaim, wait until Ready, and resolve its backing Pod."""
        custom_api, _ = self._ensure_clients()
        ns = namespace or self.settings.namespace
        pool = warmpool or self.settings.warmpool
        timeout = ready_timeout if ready_timeout is not None else self.settings.ready_timeout
        claim_name = validate_claim_name(name) if name else generate_claim_name()

        lifecycle: dict[str, Any] = {"shutdownPolicy": "Delete"}
        if ttl_seconds is not None:
            if ttl_seconds <= 0:
                raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds}")
            shutdown_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
            lifecycle["shutdownTime"] = shutdown_at.strftime("%Y-%m-%dT%H:%M:%SZ")

        body: dict[str, Any] = {
            "apiVersion": f"{CLAIM_GROUP}/{CLAIM_VERSION}",
            "kind": "SandboxClaim",
            "metadata": {
                "name": claim_name,
                "namespace": ns,
                "labels": {
                    MANAGED_BY_LABEL: MANAGED_BY_VALUE,
                    SESSION_ID_LABEL: session_id,
                },
            },
            "spec": {
                "warmPoolRef": {"name": pool},
                "lifecycle": lifecycle,
            },
        }

        logger.info(
            "Creating SandboxClaim %s/%s from warmpool '%s'",
            ns,
            claim_name,
            pool,
        )
        try:
            created = custom_api.create_namespaced_custom_object(
                group=CLAIM_GROUP,
                version=CLAIM_VERSION,
                namespace=ns,
                plural=CLAIM_PLURAL,
                body=body,
            )
        except ApiException as exc:
            raise SandboxProvisionError(
                f"Failed to create SandboxClaim '{claim_name}' in namespace '{ns}': "
                f"HTTP {exc.status} {exc.reason}"
            ) from exc

        claim_uid = str((created.get("metadata") or {}).get("uid") or "")
        rv = str((created.get("metadata") or {}).get("resourceVersion") or "0")

        try:
            ready_claim, sandbox_name = self.wait_for_claim_ready(
                claim_name=claim_name,
                namespace=ns,
                initial_claim=created,
                resource_version=rv,
                timeout=timeout,
            )
            return self._resolve_handle(
                claim_obj=ready_claim,
                sandbox_name=sandbox_name,
                namespace=ns,
                warmpool=pool,
                keep_alive=keep_alive,
            )
        except Exception:
            logger.warning(
                "Cleaning up failed SandboxClaim %s/%s after provisioning error",
                ns,
                claim_name,
            )
            try:
                self.delete_claim(claim_name, namespace=ns, claim_uid=claim_uid or None)
            except Exception as cleanup_exc:  # pragma: no cover - best effort
                logger.warning("Failed to clean up claim %s: %s", claim_name, cleanup_exc)
            raise

    def wait_for_claim_ready(
        self,
        *,
        claim_name: str,
        namespace: str,
        initial_claim: dict[str, Any] | None = None,
        resource_version: str = "0",
        timeout: int = 60,
    ) -> tuple[dict[str, Any], str]:
        """Watch a SandboxClaim until Ready=True or a terminal failure occurs."""
        custom_api, _ = self._ensure_clients()

        if initial_claim is not None:
            ready, sandbox_name = check_claim_ready_state(initial_claim)
            if ready and sandbox_name:
                return initial_claim, sandbox_name

        deadline = time.monotonic() + timeout
        rv = resource_version or "0"
        field_selector = f"metadata.name={claim_name}"

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            w = watch.Watch()
            try:
                for event in w.stream(
                    custom_api.list_namespaced_custom_object,
                    group=CLAIM_GROUP,
                    version=CLAIM_VERSION,
                    namespace=namespace,
                    plural=CLAIM_PLURAL,
                    field_selector=field_selector,
                    resource_version=rv,
                    timeout_seconds=max(1, int(remaining)),
                ):
                    event_type = event.get("type")
                    obj = event.get("object")
                    if not isinstance(obj, dict):
                        continue

                    if event_type == "ERROR":
                        code = obj.get("code")
                        if code == 410:
                            logger.debug("Watch 410 Gone for claim %s; re-fetching", claim_name)
                            w.stop()
                            latest = self._get_claim(claim_name, namespace)
                            ready, sandbox_name = check_claim_ready_state(latest)
                            if ready and sandbox_name:
                                return latest, sandbox_name
                            rv = "0"
                            break
                        raise SandboxProvisionError(
                            f"Watch error for SandboxClaim '{claim_name}': {obj.get('message', obj)}"
                        )

                    if event_type == "DELETED":
                        w.stop()
                        raise SandboxProvisionError(
                            f"SandboxClaim '{claim_name}' was deleted before becoming Ready"
                        )

                    rv = str((obj.get("metadata") or {}).get("resourceVersion") or rv)
                    ready, sandbox_name = check_claim_ready_state(obj)
                    if ready and sandbox_name:
                        w.stop()
                        return obj, sandbox_name

                    if time.monotonic() >= deadline:
                        w.stop()
                        break
            except ApiException as exc:
                if exc.status == 410:
                    logger.debug(
                        "Watch ApiException 410 Gone for claim %s; re-fetching",
                        claim_name,
                    )
                    latest = self._get_claim(claim_name, namespace)
                    ready, sandbox_name = check_claim_ready_state(latest)
                    if ready and sandbox_name:
                        return latest, sandbox_name
                    rv = "0"
                    continue
                raise SandboxProvisionError(
                    f"Error watching SandboxClaim '{claim_name}': HTTP {exc.status} {exc.reason}"
                ) from exc
            finally:
                w.stop()

        # Final point-in-time check before timing out
        latest = self._get_claim(claim_name, namespace)
        ready, sandbox_name = check_claim_ready_state(latest)
        if ready and sandbox_name:
            return latest, sandbox_name

        raise SandboxProvisionError(
            f"Timed out after {timeout}s waiting for SandboxClaim '{claim_name}' to become Ready"
        )

    def _get_claim(self, claim_name: str, namespace: str) -> dict[str, Any]:
        custom_api, _ = self._ensure_clients()
        try:
            return custom_api.get_namespaced_custom_object(
                group=CLAIM_GROUP,
                version=CLAIM_VERSION,
                namespace=namespace,
                plural=CLAIM_PLURAL,
                name=claim_name,
            )
        except ApiException as exc:
            if exc.status == 404:
                raise SandboxNotFoundError(
                    f"SandboxClaim '{claim_name}' not found in namespace '{namespace}'"
                ) from exc
            raise SandboxError(
                f"Failed to read SandboxClaim '{claim_name}': HTTP {exc.status} {exc.reason}"
            ) from exc

    def resolve_existing_claim(
        self,
        claim_name: str,
        *,
        namespace: str | None = None,
    ) -> SandboxHandle:
        """Resolve an existing SandboxClaim in Kubernetes into a SandboxHandle."""
        ns = namespace or self.settings.namespace
        claim_obj = self._get_claim(claim_name, ns)
        ready, sandbox_name = check_claim_ready_state(claim_obj)
        if not ready or not sandbox_name:
            rv = str((claim_obj.get("metadata") or {}).get("resourceVersion") or "0")
            claim_obj, sandbox_name = self.wait_for_claim_ready(
                claim_name=claim_name,
                namespace=ns,
                initial_claim=claim_obj,
                resource_version=rv,
                timeout=self.settings.ready_timeout,
            )

        warmpool = str(((claim_obj.get("spec") or {}).get("warmPoolRef") or {}).get("name") or "")
        return self._resolve_handle(
            claim_obj=claim_obj,
            sandbox_name=sandbox_name,
            namespace=ns,
            warmpool=warmpool,
            keep_alive=True,
        )

    def _resolve_handle(
        self,
        *,
        claim_obj: dict[str, Any],
        sandbox_name: str,
        namespace: str,
        warmpool: str,
        keep_alive: bool,
    ) -> SandboxHandle:
        custom_api, core_v1 = self._ensure_clients()

        try:
            sandbox_obj = custom_api.get_namespaced_custom_object(
                group=SANDBOX_GROUP,
                version=SANDBOX_VERSION,
                namespace=namespace,
                plural=SANDBOX_PLURAL,
                name=sandbox_name,
            )
        except ApiException as exc:
            raise SandboxProvisionError(
                f"Failed to read Sandbox '{sandbox_name}' in namespace '{namespace}': "
                f"HTTP {exc.status} {exc.reason}"
            ) from exc

        sb_meta = sandbox_obj.get("metadata") or {}
        sb_annotations = sb_meta.get("annotations") or {}
        sb_labels = sb_meta.get("labels") or {}
        pod_name = sb_annotations.get(POD_NAME_ANNOTATION) or sandbox_name
        launch_type = str(sb_labels.get(LAUNCH_TYPE_LABEL) or "unknown")

        try:
            pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)
        except ApiException as exc:
            raise SandboxProvisionError(
                f"Failed to read Pod '{pod_name}' in namespace '{namespace}': "
                f"HTTP {exc.status} {exc.reason}"
            ) from exc

        containers = (pod.spec.containers if pod.spec and pod.spec.containers else [])
        if not containers:
            raise SandboxProvisionError(f"Pod '{pod_name}' has no containers")

        container_names = [c.name for c in containers]
        container_name = (
            self.settings.container
            if self.settings.container in container_names
            else container_names[0]
        )

        claim_meta = claim_obj.get("metadata") or {}
        return SandboxHandle(
            claim_name=str(claim_meta.get("name") or ""),
            claim_uid=str(claim_meta.get("uid") or ""),
            sandbox_name=sandbox_name,
            pod_name=str(pod_name),
            container_name=str(container_name),
            namespace=namespace,
            warmpool=warmpool,
            launch_type=launch_type,
            workdir=self.settings.workdir,
            keep_alive=keep_alive,
            created_at=str(claim_meta.get("creationTimestamp") or ""),
        )

    def list_claims(
        self,
        *,
        namespace: str | None = None,
        label_selector: str | None = None,
    ) -> list[ClaimSummary]:
        """List SandboxClaims in a namespace with bound Sandbox/Pod metadata."""
        custom_api, _ = self._ensure_clients()
        ns = namespace or self.settings.namespace

        kwargs: dict[str, Any] = {}
        if label_selector:
            kwargs["label_selector"] = label_selector

        claims_resp = custom_api.list_namespaced_custom_object(
            group=CLAIM_GROUP,
            version=CLAIM_VERSION,
            namespace=ns,
            plural=CLAIM_PLURAL,
            **kwargs,
        )
        sandboxes_by_name: dict[str, dict[str, Any]] = {}
        try:
            sb_resp = custom_api.list_namespaced_custom_object(
                group=SANDBOX_GROUP,
                version=SANDBOX_VERSION,
                namespace=ns,
                plural=SANDBOX_PLURAL,
            )
            for sb in sb_resp.get("items") or []:
                sb_name = (sb.get("metadata") or {}).get("name")
                if sb_name:
                    sandboxes_by_name[str(sb_name)] = sb
        except ApiException as exc:
            logger.debug("Could not list Sandboxes for enrichment: %s", exc)

        summaries: list[ClaimSummary] = []
        for item in claims_resp.get("items") or []:
            meta = item.get("metadata") or {}
            labels = meta.get("labels") or {}
            annotations = meta.get("annotations") or {}
            status = item.get("status") or {}

            sandbox_name = (status.get("sandbox") or {}).get("name") or annotations.get(
                SANDBOX_NAME_ANNOTATION
            )

            ready = False
            reason: str | None = None
            for cond in status.get("conditions") or []:
                if isinstance(cond, dict) and cond.get("type") == "Ready":
                    ready = cond.get("status") == "True"
                    reason = cond.get("reason")
                    break

            pod_name: str | None = None
            launch_type: str | None = None
            if sandbox_name and sandbox_name in sandboxes_by_name:
                sb_meta = sandboxes_by_name[sandbox_name].get("metadata") or {}
                pod_name = (sb_meta.get("annotations") or {}).get(
                    POD_NAME_ANNOTATION
                ) or sandbox_name
                launch_type = (sb_meta.get("labels") or {}).get(LAUNCH_TYPE_LABEL)
            elif sandbox_name:
                pod_name = str(sandbox_name)

            created_at = meta.get("creationTimestamp")
            summaries.append(
                ClaimSummary(
                    claim_name=str(meta.get("name") or ""),
                    sandbox_name=str(sandbox_name) if sandbox_name else None,
                    pod_name=str(pod_name) if pod_name else None,
                    namespace=ns,
                    ready=ready,
                    reason=str(reason) if reason else None,
                    launch_type=str(launch_type) if launch_type else None,
                    created_at=str(created_at) if created_at else None,
                    age_seconds=_parse_age_seconds(created_at),
                    managed_by=labels.get(MANAGED_BY_LABEL),
                    session_id=labels.get(SESSION_ID_LABEL),
                )
            )
        return summaries

    def delete_claim(
        self,
        claim_name: str,
        *,
        namespace: str | None = None,
        claim_uid: str | None = None,
    ) -> bool:
        """Delete a SandboxClaim (with optional UID precondition). Ignores 404."""
        custom_api, _ = self._ensure_clients()
        ns = namespace or self.settings.namespace

        delete_kwargs: dict[str, Any] = {}
        if claim_uid:
            delete_kwargs["body"] = client.V1DeleteOptions(
                preconditions=client.V1Preconditions(uid=claim_uid)
            )

        logger.info("Deleting SandboxClaim %s/%s", ns, claim_name)
        try:
            custom_api.delete_namespaced_custom_object(
                group=CLAIM_GROUP,
                version=CLAIM_VERSION,
                namespace=ns,
                plural=CLAIM_PLURAL,
                name=claim_name,
                **delete_kwargs,
            )
            return True
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise SandboxError(
                f"Failed to delete SandboxClaim '{claim_name}': HTTP {exc.status} {exc.reason}"
            ) from exc

    def _run_exec_no_stdin(
        self,
        *,
        pod_name: str,
        container_name: str,
        command: list[str],
        namespace: str,
        timeout_seconds: int,
    ) -> ExecResult:
        _, core_v1 = self._ensure_clients()
        ws = stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            namespace,
            container=container_name,
            command=command,
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
            _preload_content=False,
        )

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        deadline = time.monotonic() + timeout_seconds
        timed_out = False

        try:
            while ws.is_open():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                ws.update(timeout=min(0.5, remaining))
                if ws.peek_stdout():
                    stdout_parts.append(ws.read_stdout())
                if ws.peek_stderr():
                    stderr_parts.append(ws.read_stderr())

            # Drain any buffered output after process exit
            if ws.peek_stdout():
                stdout_parts.append(ws.read_stdout())
            if ws.peek_stderr():
                stderr_parts.append(ws.read_stderr())

            if timed_out:
                return ExecResult(
                    exit_code=-1,
                    stdout="".join(stdout_parts),
                    stderr="".join(stderr_parts),
                    timed_out=True,
                )

            exit_code = _extract_ws_exit_code(ws)
            return ExecResult(
                exit_code=exit_code,
                stdout="".join(stdout_parts),
                stderr="".join(stderr_parts),
                timed_out=False,
            )
        finally:
            ws.close()

    def exec_command(
        self,
        *,
        pod_name: str,
        container_name: str,
        command: str,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
        env: dict[str, str] | None = None,
        namespace: str | None = None,
    ) -> ExecResult:
        """Execute a bash command inside the sandbox pod."""
        ns = namespace or self.settings.namespace
        timeout = timeout_seconds if timeout_seconds is not None else self.settings.exec_timeout
        if timeout <= 0:
            raise ValueError(f"timeout_seconds must be positive, got {timeout}")
        effective_cwd = (
            normalize_remote_path(cwd, self.settings.workdir)
            if cwd is not None
            else self.settings.workdir
        )
        argv = build_bash_command(command, effective_cwd, env=env)
        return self._run_exec_no_stdin(
            pod_name=pod_name,
            container_name=container_name,
            command=argv,
            namespace=ns,
            timeout_seconds=timeout,
        )

    def write_file(
        self,
        *,
        pod_name: str,
        container_name: str,
        remote_path: str,
        content: bytes,
        mode: int = 0o644,
        workdir: str | None = None,
        namespace: str | None = None,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Write binary-safe file bytes into the sandbox via length-framed base64 tar."""
        _, core_v1 = self._ensure_clients()
        ns = namespace or self.settings.namespace
        base_workdir = workdir or self.settings.workdir
        resolved = normalize_remote_path(remote_path, base_workdir)

        parent_dir = posixpath.dirname(resolved)
        basename = posixpath.basename(resolved)
        if not basename or basename in {".", ".."}:
            raise SandboxFileError(f"Cannot write to directory path: {resolved}")

        b64_payload, payload_len = build_tar_b64_payload(basename, content, mode=mode)
        timeout = timeout_seconds if timeout_seconds is not None else self.settings.exec_timeout
        deadline = time.monotonic() + timeout

        ws = stream(
            core_v1.connect_get_namespaced_pod_exec,
            pod_name,
            ns,
            container=container_name,
            command=["/bin/sh", "-c", _WRITE_FILE_SH, "_", str(payload_len), parent_dir],
            stderr=True,
            stdin=True,
            stdout=True,
            tty=False,
            _preload_content=False,
        )

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        timed_out = False

        try:
            for offset in range(0, payload_len, TAR_CHUNK_SIZE):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                if not ws.is_open():
                    break
                chunk = b64_payload[offset : offset + TAR_CHUNK_SIZE]
                ws.write_stdin(chunk)
                ws.update(timeout=0.05)
                if ws.peek_stdout():
                    stdout_parts.append(ws.read_stdout())
                if ws.peek_stderr():
                    stderr_parts.append(ws.read_stderr())

            while not timed_out and ws.is_open():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                ws.update(timeout=min(0.2, remaining))
                if ws.peek_stdout():
                    stdout_parts.append(ws.read_stdout())
                if ws.peek_stderr():
                    stderr_parts.append(ws.read_stderr())

            if ws.peek_stdout():
                stdout_parts.append(ws.read_stdout())
            if ws.peek_stderr():
                stderr_parts.append(ws.read_stderr())

            if timed_out:
                raise SandboxFileError(
                    f"Timed out after {timeout}s writing file '{resolved}'"
                )

            exit_code = _extract_ws_exit_code(ws)
            if exit_code != 0:
                err_msg = "".join(stderr_parts).strip() or "".join(stdout_parts).strip()
                raise SandboxFileError(
                    f"Failed to write '{resolved}' (exit_code={exit_code}): {err_msg}"
                )
        finally:
            ws.close()

        return {
            "path": resolved,
            "bytes_written": len(content),
            "mode": oct(mode),
        }

    def read_file(
        self,
        *,
        pod_name: str,
        container_name: str,
        remote_path: str,
        max_bytes: int = 10_485_760,
        workdir: str | None = None,
        namespace: str | None = None,
        timeout_seconds: int | None = None,
    ) -> tuple[str, bytes]:
        """Read exact file bytes from the sandbox via exit-code-mapped base64 exec."""
        if max_bytes < 0:
            raise ValueError(f"max_bytes must be non-negative, got {max_bytes}")

        ns = namespace or self.settings.namespace
        base_workdir = workdir or self.settings.workdir
        resolved = normalize_remote_path(remote_path, base_workdir)
        timeout = timeout_seconds if timeout_seconds is not None else self.settings.exec_timeout

        result = self._run_exec_no_stdin(
            pod_name=pod_name,
            container_name=container_name,
            command=["/bin/sh", "-c", _READ_FILE_SH, "_", resolved, str(max_bytes)],
            namespace=ns,
            timeout_seconds=timeout,
        )

        if result.timed_out:
            raise SandboxFileError(f"Timed out after {timeout}s reading '{resolved}'")
        if result.exit_code == 44:
            raise SandboxFileNotFoundError(f"File not found: {resolved}")
        if result.exit_code == 46:
            raise SandboxIsDirectoryError(f"Path is a directory: {resolved}")
        if result.exit_code == 45:
            actual = result.stderr.strip() or "unknown"
            raise SandboxFileTooLargeError(
                f"File '{resolved}' ({actual} bytes) exceeds max_bytes ({max_bytes})"
            )
        if result.exit_code != 0:
            raise SandboxFileError(
                f"Failed to read '{resolved}' (exit_code={result.exit_code}): "
                f"{result.stderr.strip()}"
            )

        try:
            raw = base64.b64decode(result.stdout)
        except Exception as exc:
            raise SandboxFileError(
                f"Failed to base64-decode contents of '{resolved}': {exc}"
            ) from exc

        return resolved, raw

    def list_files(
        self,
        *,
        pod_name: str,
        container_name: str,
        remote_path: str = "/workspace",
        max_depth: int = 2,
        workdir: str | None = None,
        namespace: str | None = None,
        timeout_seconds: int | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """List files and directories under ``remote_path`` up to ``max_depth``."""
        if max_depth < 0:
            raise ValueError(f"max_depth must be non-negative, got {max_depth}")

        ns = namespace or self.settings.namespace
        base_workdir = workdir or self.settings.workdir
        resolved = normalize_remote_path(remote_path, base_workdir)
        timeout = timeout_seconds if timeout_seconds is not None else self.settings.exec_timeout

        result = self._run_exec_no_stdin(
            pod_name=pod_name,
            container_name=container_name,
            command=["/bin/sh", "-c", _LIST_FILES_SH, "_", resolved, str(max_depth)],
            namespace=ns,
            timeout_seconds=timeout,
        )

        if result.timed_out:
            raise SandboxFileError(f"Timed out after {timeout}s listing '{resolved}'")
        if result.exit_code == 44:
            raise SandboxFileNotFoundError(f"Path not found: {resolved}")
        if result.exit_code != 0:
            raise SandboxFileError(
                f"Failed to list '{resolved}' (exit_code={result.exit_code}): "
                f"{result.stderr.strip()}"
            )

        entries: list[dict[str, Any]] = []
        for record in result.stdout.split("\0"):
            if not record:
                continue
            parts = record.split("\t", 3)
            if len(parts) != 4:
                continue
            type_code, size_str, perms, entry_path = parts
            if entry_path == resolved and type_code == "d":
                continue
            try:
                size = int(size_str)
            except ValueError:
                size = 0
            entries.append(
                {
                    "path": entry_path,
                    "name": posixpath.basename(entry_path) or entry_path,
                    "type": _FIND_TYPE_MAP.get(type_code, type_code),
                    "size": size,
                    "permissions": perms,
                }
            )

        entries.sort(key=lambda item: item["path"])
        return resolved, entries
