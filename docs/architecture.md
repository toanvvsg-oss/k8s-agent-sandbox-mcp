# Architecture Specification: `k8s-agent-sandbox-mcp`

## 1. Overview & Design Goals

`k8s-agent-sandbox-mcp` is a **Host-Side Orchestrator MCP Server** that gives local AI coding agents (Antigravity, Claude Code, etc.) isolated, disposable Kubernetes execution environments powered by [`kubernetes-sigs/agent-sandbox`](https://github.com/kubernetes-sigs/agent-sandbox) (`v1beta1`).

### Core Architectural Properties
1. **Brain on Host, Hands in Sandbox Pod:** Your AI client stays on your workstation (authenticated with your personal subscription), while untrusted command execution and file manipulation happen inside an isolated Kubernetes `Sandbox` Pod with **zero credentials, tokens, or API keys** inside the container (`automountServiceAccountToken: false`).
2. **GKE Agent Sandbox Ready (No `port-forward` Dependency):** All execution and file transfer run over the **Kubernetes Exec API** (`CoreV1Api.connect_get_namespaced_pod_exec`). Unlike `kubectl port-forward` (which fails on GKE gVisor nodes), the K8s Exec API works identically on local `kind` (`runc`) and **GKE Agent Sandbox** (`runtimeClassName: gvisor`) without requiring `sandbox-router`, `Gateway`, or a custom daemon inside the container image.
3. **Sub-Second Checkout via `SandboxWarmPool`:** Uses `SandboxClaim` (`extensions.agents.x-k8s.io/v1beta1`) against a pre-warmed `SandboxWarmPool`, plus lazy session auto-provisioning and automatic teardown when the MCP session ends.
4. **Pluggable Capability Modules:** Core lifecycle + K8s transport are decoupled from MCP tool capabilities (`lifecycle`, `shell`, `filesystem`, and future `gui` / `browser` computer-use modules).

```mermaid
flowchart LR
    Agent["Host AI Agent\n(Antigravity / Claude Code)"] -- "MCP (stdio)" --> MCP["k8s-agent-sandbox-mcp\n(Host Python Process)"]
    MCP -- "CustomObjectsApi\n(SandboxClaim v1beta1)" --> K8sAPI["Kubernetes API Server\n(kind locally / GKE in prod)"]
    MCP -- "CoreV1Api Exec Stream\n(bash + length-framed base64 tar)" --> K8sAPI
    K8sAPI --> Controller["agent-sandbox-controller"]
    Controller -- "Adopts warm pod" --> Pool["SandboxWarmPool"]
    K8sAPI -- "kubelet exec" --> Pod["Claimed Sandbox Pod\n(runc on kind / gVisor on GKE)"]
```

---

## 2. Repository Layout

```text
k8s-agent-sandbox-mcp/
├── mise.toml                          # Local dev tools: kind, kubectl
├── pyproject.toml                     # Python >=3.11, mcp, kubernetes!=36.0.0, pydantic
├── docs/
│   ├── research.md                    # Upstream CRD & cluster findings
│   └── architecture.md                # This specification
├── manifests/
│   ├── base/
│   │   ├── kustomization.yaml
│   │   ├── sandbox-template.yaml      # python-sandbox-template (v1beta1)
│   │   └── sandbox-warmpool.yaml      # python-sandbox-warmpool (replicas: 2)
│   └── overlays/
│       ├── kind/
│       │   └── kustomization.yaml     # Local kind overlay (runc)
│       └── gke/
│           ├── kustomization.yaml     # Production GKE Agent Sandbox overlay
│           └── gvisor-patch.yaml      # Adds runtimeClassName: gvisor + non-root securityContext
├── src/
│   └── k8s_agent_sandbox_mcp/
│       ├── __init__.py
│       ├── config.py                  # Env-based configuration (Settings)
│       ├── k8s_backend.py             # K8s CustomObjects + Exec + binary-safe tar transport
│       ├── session.py                 # SandboxSessionManager (active claim cache + auto-cleanup)
│       ├── server.py                  # FastMCP server + lifespan + entrypoint
│       └── capabilities/
│           ├── __init__.py            # Capability registration protocol
│           ├── lifecycle.py           # sandbox_create, sandbox_list, sandbox_delete
│           ├── shell.py               # sandbox_exec
│           └── filesystem.py          # sandbox_read_file, sandbox_write_file, sandbox_list_files
└── tests/
    ├── test_unit.py                   # Unit tests for backend framing, config, and session manager
    └── test_e2e_kind.py               # Live MCP stdio E2E test against kind-agent-sandbox-dev
```

---

## 3. Configuration (`config.py`)

Settings are loaded from environment variables (with sensible defaults for local `kind` out of the box):

| Env Var | Default | Purpose |
|---|---|---|
| `KUBECONFIG` | *(standard `~/.kube/config`)* | Path to kubeconfig |
| `KUBE_CONTEXT` | `None` *(uses active context)* | Explicit kubeconfig context (e.g. `kind-agent-sandbox-dev` or GKE context) |
| `SANDBOX_NAMESPACE` | `"default"` | Target namespace for `SandboxClaim`s |
| `SANDBOX_WARMPOOL` | `"python-sandbox-warmpool"` | Default `SandboxWarmPool` name |
| `SANDBOX_CONTAINER` | `"sandbox"` | Default container name (fallback to `pod.spec.containers[0].name`) |
| `SANDBOX_WORKDIR` | `"/workspace"` | Default working directory inside the pod |
| `SANDBOX_AUTO_CREATE` | `"true"` | Automatically claim a warm sandbox if `sandbox_exec` / FS tools are called with no active claim |
| `SANDBOX_CLEANUP_ON_EXIT` | `"true"` | Delete claims created during this MCP session (unless `keep_alive=True` on creation) when MCP server exits |
| `SANDBOX_READY_TIMEOUT` | `"60"` | Seconds to wait for `SandboxClaim` readiness |
| `SANDBOX_EXEC_TIMEOUT` | `"120"` | Default command execution timeout in seconds |

---

## 4. Critical Implementation Details (`k8s_backend.py`)

### 4.1 Dependency Pin
`pyproject.toml` MUST constrain `kubernetes>=30.0.0,!=36.0.0` (matching upstream `agent-sandbox`, as `36.0.0` has a broken SA token regression) and `mcp>=1.2.0`.

### 4.2 `SandboxClaim` Lifecycle (`extensions.agents.x-k8s.io/v1beta1`)
1. **Create:** Generate DNS-1123 claim name `mcp-sandbox-<8-char-hex>` if caller omits `name`. Label with:
   - `app.kubernetes.io/managed-by: k8s-agent-sandbox-mcp`
   - `sandbox.mcp/session-id: <uuid>`
   Set `spec.warmPoolRef.name` and `spec.lifecycle.shutdownPolicy = "Delete"` (plus optional `shutdownTime` computed from `ttl_seconds`).
2. **Wait for Ready:** Poll/watch `sandboxclaims` (`field_selector=f"metadata.name={claim_name}"`) until:
   - `Ready` condition has `status == "True"` and `status.sandbox.name` is non-empty.
   - Immediately raise a descriptive `SandboxProvisionError` if `Ready` is `"False"` with a terminal reason (`TemplateNotFound`, `WarmPoolNotFound`, `InvalidMetadata`, `EnvVarsInjectionRejected`, `VolumeClaimTemplatesError`, `ClaimExpired`, `SandboxExpired`, `InvalidConfiguration`, `PodFailed`, `PodSucceeded`).
   - Handle `410 Gone` watch expiry gracefully by re-fetching the object and restarting watch with `resource_version="0"`.
3. **Resolve Pod & Container:**
   - Read `Sandbox` (`agents.x-k8s.io/v1beta1`, plural `sandboxes`, name `status.sandbox.name`).
   - Resolve `pod_name = sandbox["metadata"].get("annotations", {}).get("agents.x-k8s.io/pod-name") or sandbox_name`.
   - Read `Pod` via `CoreV1Api.read_namespaced_pod`, verify `SANDBOX_CONTAINER` exists in `[c.name for c in pod.spec.containers]` (otherwise pick `containers[0].name`).
4. **Delete:** Delete `SandboxClaim` with `V1DeleteOptions(preconditions=V1Preconditions(uid=claim_uid))` if `claim_uid` is known, ignoring `404`.

### 4.3 Reliable Command Execution (`exec_command`)
Use `kubernetes.stream.stream(core_v1.connect_get_namespaced_pod_exec, ..., _preload_content=False, stdin=False, stdout=True, stderr=True, tty=False)`:
- Wrap user command to run in `cwd` (default `SANDBOX_WORKDIR`):
  `["/bin/bash", "-lc", f"cd -- {shlex.quote(cwd)} && {command}"]` (with optional exported `env` vars prepended safely via `export KEY=quoted_val`).
- Drive `ws.update(timeout=0.5)` in a deadline loop (`time.monotonic() < deadline`), accumulating `ws.read_stdout()` and `ws.read_stderr()`.
- If deadline expires while `ws.is_open()`, close `ws.close()` and return `ExecResult(exit_code=-1, stdout=..., stderr=..., timed_out=True)`.
- Extract `exit_code = ws.returncode if ws.returncode is not None else 0`.
- **Note:** Run blocking K8s client calls via `anyio.to_thread.run_sync` (or `asyncio.to_thread`) inside async FastMCP tool handlers so the MCP event loop never blocks.

### 4.4 Binary-Safe, Stdin-EOF-Safe File Transfer
Python's `kubernetes.stream` `WSClient` has two classic pitfalls:
1. It decodes stdout/stdin frames as UTF-8 strings by default, corrupting raw binary bytes.
2. It does not send a WebSocket half-close stdin-EOF frame, causing `tar -xf -` to hang indefinitely waiting for EOF.

**Solution — Length-Framed Base64 Tar over Exec:**
- **`write_file(pod, container, remote_path, content_bytes, mode=0o644)`**:
  1. Resolve `remote_path` relative to `SANDBOX_WORKDIR` if not absolute (`posixpath.normpath(posixpath.join(workdir, remote_path))`).
  2. Create an in-memory tar archive (`io.BytesIO`) containing a single `TarInfo(name=basename)` with `size=len(content_bytes)`, `mode=mode`, `mtime=int(time.time())`.
  3. Base64-encode the tar bytes to an ASCII string `b64_payload` with exact byte/char length `n = len(b64_payload)`.
  4. Start `stream(..., command=["/bin/sh", "-c", 'mkdir -p "$2" && head -c "$1" | base64 -d | tar -xf - -C "$2"', "_", str(n), parent_dir], stdin=True, stdout=True, stderr=True, tty=False, _preload_content=False)`.
  5. Write `b64_payload` in 32 KiB chunks via `ws.write_stdin(chunk)` while pumping `ws.update(timeout=0.2)`.
  6. Because `head -c "$1"` reads **exact `n` bytes** and immediately exits, `base64 -d | tar -xf -` receives a clean pipe EOF and exits with `0`—zero hang, 100% binary-safe, no `kubectl` binary needed!
- **`read_file(pod, container, remote_path, max_bytes=10_485_760)`**:
  1. Resolve `remote_path` relative to `SANDBOX_WORKDIR` if not absolute.
  2. Exec `["/bin/sh", "-c", 'if [ ! -e "$1" ]; then exit 44; fi; if [ -d "$1" ]; then exit 46; fi; sz=$(wc -c < "$1"); if [ "$sz" -gt "$2" ]; then echo "$sz" >&2; exit 45; fi; base64 "$1"', "_", resolved_path, str(max_bytes)]` with `stdin=False`.
  3. Map exit code `44` -> file not found error, `46` -> is a directory error, `45` -> file exceeds `max_bytes` error; on `0`, `base64.b64decode(stdout)` yields exact bytes!

---

## 5. MCP Tool Surface

All tools accept an optional `sandbox: str | None = None` (`SandboxClaim` name).
- When `sandbox` is omitted, `SandboxSessionManager` uses the session's current active sandbox (or lazily creates one from `SANDBOX_WARMPOOL` if `SANDBOX_AUTO_CREATE=true`).

### 5.1 Lifecycle Capability (`capabilities/lifecycle.py`)
- **`sandbox_create(name: str | None = None, warmpool: str | None = None, ttl_seconds: int | None = 3600, keep_alive: bool = False, set_active: bool = True)`**
  Claims a sandbox from the warm pool, waits until Ready, sets it active if `set_active=True`, and returns `{claim_name, sandbox_name, pod_name, namespace, launch_type, workdir, keep_alive}`.
- **`sandbox_list(all_in_namespace: bool = False)`**
  Lists active session sandboxes (or all `SandboxClaim`s in `SANDBOX_NAMESPACE` when `all_in_namespace=True`), showing claim name, bound sandbox/pod name, Ready status, launch type, and age.
- **`sandbox_delete(sandbox: str | None = None)`**
  Deletes the target (or current active) `SandboxClaim` and updates active pointer.

### 5.2 Shell Capability (`capabilities/shell.py`)
- **`sandbox_exec(command: str, cwd: str | None = None, timeout_seconds: int | None = None, env: dict[str, str] | None = None, sandbox: str | None = None)`**
  Runs a bash command inside the sandbox pod and returns structured result `{sandbox, exit_code, timed_out, stdout, stderr}`.

### 5.3 Filesystem Capability (`capabilities/filesystem.py`)
- **`sandbox_write_file(path: str, content: str, encoding: str = "utf-8", executable: bool = False, sandbox: str | None = None)`**
  Writes UTF-8 text or `"base64"`-encoded binary content to `path` (relative to `/workspace` or absolute), creating parent directories automatically.
- **`sandbox_read_file(path: str, encoding: str = "utf-8", max_bytes: int = 1_048_576, sandbox: str | None = None)`**
  Reads a file from the sandbox as UTF-8 text (or returns base64 string when `encoding="base64"` or if binary fallback is requested).
- **`sandbox_list_files(path: str = "/workspace", max_depth: int = 2, sandbox: str | None = None)`**
  Lists files/directories with type, size, and permissions under `path`.

### 5.4 Extension Seam for Future Computer-Use (`capabilities/__init__.py`)
Define a clean `register_all_capabilities(mcp: FastMCP, manager: SandboxSessionManager)` registry so Phase 2 capabilities (`capabilities/gui.py` for Xvfb/VNC screenshots + `xdotool` mouse/keyboard, or `capabilities/browser.py` for Playwright) simply plug in as another capability module using the exact same `manager.resolve(sandbox)` + `k8s_backend` transport!

---

## 6. Kustomize Overlays (`kind` vs. GKE Agent Sandbox)

1. **`manifests/base/`**:
   - `SandboxTemplate` (`python-sandbox-template`): `python:3.12-slim`, `command: ["sleep", "infinity"]`, `workingDir: /workspace`, `/workspace` mounted as `emptyDir: {}` owned/writable by non-root users (`emptyDir` + init or securityContext `fsGroup: 1000` / `runAsUser: 1000` works cleanly!).
     - Let's ensure `python:3.12-slim` works cleanly when non-root (`uid 1000`): in `base`, set `securityContext: { fsGroup: 1000 }` on PodSpec and `emptyDir: {}` at `/workspace` (in Kubernetes, `emptyDir` with `fsGroup: 1000` is writable by group `1000`!).
   - `SandboxWarmPool` (`python-sandbox-warmpool`): `replicas: 2`, `updateStrategy: { type: Recreate }` so template updates roll out immediately!
2. **`manifests/overlays/kind/`**:
   - References `../../base` (runs on default `runc` runtime in `kind`).
3. **`manifests/overlays/gke/`**:
   - References `../../base` and applies strategic merge / JSON patch adding:
     - `spec.podTemplate.spec.runtimeClassName: gvisor`
     - Pod `securityContext`: `runAsNonRoot: true`, `runAsUser: 1000`, `runAsGroup: 1000`, `fsGroup: 1000`, `seccompProfile: { type: RuntimeDefault }`
     - Container `securityContext`: `allowPrivilegeEscalation: false`, `capabilities: { drop: ["ALL"] }`
