# `k8s-agent-sandbox-mcp`

A **Host-Side Orchestrator MCP Server** that gives local AI coding agents (Antigravity, Claude Code, and any MCP-compatible client) isolated, disposable Kubernetes execution environments powered by [`kubernetes-sigs/agent-sandbox`](https://github.com/kubernetes-sigs/agent-sandbox) (`v1beta1`).

## Why Host-Side Orchestration?

- **Brain on Host, Hands in Sandbox Pod:** Your AI client remains on your workstation with your local authentication, while untrusted shell commands and file operations execute inside a disposable Kubernetes `Sandbox` Pod with **zero credentials or service account tokens** (`automountServiceAccountToken: false`).
- **Works Identically on `kind` and GKE gVisor:** All command execution and binary-safe file transfers run over the **Kubernetes Exec API** (using length-framed base64 tar streams) — no `kubectl port-forward` (which is unsupported on GKE gVisor), no `sandbox-router`, and no custom agent daemon required inside the container image.
- **Sub-Second Checkout & Automatic Cleanup:** Claims pre-warmed pods from a `SandboxWarmPool` lazily on first tool call and automatically deletes session-created `SandboxClaim`s when the MCP session exits.

---

## Quickstart on Local `kind`

### Prerequisites

- Docker + [`mise`](https://mise.jdx.dev/) (manages `kind` and `kubectl` via `mise.toml`)
- [`uv`](https://docs.astral.sh/uv/) (Python 3.11+)

### 1. Create a `kind` Cluster & Install `agent-sandbox`

If you do not already have a `kind-agent-sandbox-dev` cluster running:

```bash
mise install
mise exec -- kind create cluster --name agent-sandbox-dev
mise exec -- kubectl apply -f \
  https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.12/sandbox-with-extensions.yaml
mise exec -- kubectl -n agent-sandbox-system rollout status deploy/agent-sandbox-controller
```

### 2. Deploy the Sandbox Template & Warm Pool

```bash
mise exec -- kubectl apply -k manifests/overlays/kind
mise exec -- kubectl get sandboxwarmpool python-sandbox-warmpool
```

Wait until `python-sandbox-warmpool` shows `2/2` Ready replicas.

### 3. Install & Verify the MCP Server

```bash
uv sync
uv run pytest -v
```

---

## Configuring MCP Clients

### Antigravity CLI (`agy`)

```bash
agy mcp add \
  --env KUBE_CONTEXT=kind-agent-sandbox-dev \
  --env SANDBOX_NAMESPACE=default \
  --env SANDBOX_WARMPOOL=python-sandbox-warmpool \
  k8s-agent-sandbox \
  -- uv --directory /path/to/k8s-agent-sandbox-mcp run k8s-agent-sandbox-mcp
```

### Claude Code

```bash
claude mcp add k8s-agent-sandbox \
  -e KUBE_CONTEXT=kind-agent-sandbox-dev \
  -e SANDBOX_NAMESPACE=default \
  -e SANDBOX_WARMPOOL=python-sandbox-warmpool \
  -- uv --directory /path/to/k8s-agent-sandbox-mcp run k8s-agent-sandbox-mcp
```

Or in `.mcp.json` / MCP client config:

```json
{
  "mcpServers": {
    "k8s-agent-sandbox": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/k8s-agent-sandbox-mcp",
        "run",
        "k8s-agent-sandbox-mcp"
      ],
      "env": {
        "KUBE_CONTEXT": "kind-agent-sandbox-dev",
        "SANDBOX_NAMESPACE": "default",
        "SANDBOX_WARMPOOL": "python-sandbox-warmpool"
      }
    }
  }
}
```

---

## Available MCP Tools

All execution and filesystem tools accept an optional `sandbox` (`SandboxClaim` name). If omitted, the server uses the session's active sandbox—or automatically claims one from `SANDBOX_WARMPOOL` when `SANDBOX_AUTO_CREATE=true`.

| Tool | Description |
|---|---|
| `sandbox_create` | Claim a sandbox from a warm pool (`name`, `warmpool`, `ttl_seconds`, `keep_alive`, `set_active`). |
| `sandbox_list` | List sandboxes in the current MCP session (or all `SandboxClaim`s in the namespace when `all_in_namespace=true`). |
| `sandbox_delete` | Delete a `SandboxClaim` (defaults to the active sandbox) and release its backing Pod. |
| `sandbox_exec` | Run a bash command inside the sandbox (`command`, `cwd`, `timeout_seconds`, `env`, `sandbox`) returning exit code, timeout flag, stdout, and stderr. |
| `sandbox_write_file` | Write UTF-8 text or `base64`-encoded binary bytes (`path`, `content`, `encoding`, `executable`, `sandbox`) via binary-safe length-framed tar over Exec. |
| `sandbox_read_file` | Read a file as UTF-8 text or `base64` (`path`, `encoding`, `max_bytes`, `sandbox`), with automatic base64 fallback for binary files. |
| `sandbox_list_files` | List files and directories under `path` up to `max_depth` with type, size, and permissions. |

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `KUBECONFIG` | `~/.kube/config` | Path to kubeconfig file. |
| `KUBE_CONTEXT` | *(active context)* | Explicit kubeconfig context (e.g. `kind-agent-sandbox-dev` or a GKE context). |
| `SANDBOX_NAMESPACE` | `default` | Target Kubernetes namespace for `SandboxClaim`s. |
| `SANDBOX_WARMPOOL` | `python-sandbox-warmpool` | Default `SandboxWarmPool` name. |
| `SANDBOX_CONTAINER` | `sandbox` | Default container name (falls back to the Pod's first container). |
| `SANDBOX_WORKDIR` | `/workspace` | Default working directory inside the sandbox container. |
| `SANDBOX_AUTO_CREATE` | `true` | Automatically claim a warm sandbox on first `sandbox_exec` or filesystem call. |
| `SANDBOX_CLEANUP_ON_EXIT` | `true` | Automatically delete session-created claims (unless `keep_alive=true`) when the MCP server exits. |
| `SANDBOX_READY_TIMEOUT` | `60` | Seconds to wait for a `SandboxClaim` to become Ready. |
| `SANDBOX_EXEC_TIMEOUT` | `120` | Default command execution timeout in seconds. |
| `MCP_LOG_LEVEL` | `INFO` | Server log verbosity (strictly written to `stderr`; `stdout` is reserved for MCP JSON-RPC). |

---

## Switching to GKE Agent Sandbox (gVisor)

No code changes are required to move from local `kind` to **GKE Agent Sandbox**:

1. Provision a GKE Standard cluster with a gVisor node pool (`--sandbox type=gvisor`) and install the `agent-sandbox` controller (`v1.0.12`).
2. Apply the hardened GKE overlay (adds `runtimeClassName: gvisor`, `runAsNonRoot: true`, `runAsUser/runAsGroup/fsGroup: 1000`, `seccompProfile: RuntimeDefault`, `allowPrivilegeEscalation: false`, and `capabilities.drop: ["ALL"]`):

   ```bash
   kubectl apply -k manifests/overlays/gke
   ```

3. Point `KUBE_CONTEXT` in your MCP client config to your GKE kubeconfig context (and optionally set `SANDBOX_NAMESPACE` / `SANDBOX_WARMPOOL`).

> **Note on GKE Networking:** By default, `SandboxTemplate` uses `networkPolicyManagement: Managed`, which enforces egress-only public internet access (blocking RFC1918 and metadata IPs) on GKE Dataplane V2 / Calico. See [docs/architecture.md](docs/architecture.md) and [docs/research.md](docs/research.md) for details.

---

## Team Multi-Tenancy & Autonomous Platform ("DIY Devin")

- **Multi-Tenant Privacy (15+ Engineers):** Running this for a larger engineering team where members **must not access each other's sandboxes** while sharing a single cost-efficient `SandboxWarmPool`? See **[docs/team-multi-tenancy.md](docs/team-multi-tenancy.md)** for the production **In-Cluster Streamable HTTP MCP Gateway + Google OIDC / IAP + Owner-Hash Guard** blueprint.
- **Slack / PR Autonomous Coding Platform + Ephemeral App Previews:** Want to wire `@agent` in Slack & GitHub PRs to `k8s-agent-sandbox-mcp` + your full-stack Ephemeral App Sandboxes (with PVC suspend/resume and Playwright verification)? See the full RFC in **[docs/autonomous-agent-platform-design.md](docs/autonomous-agent-platform-design.md)**.
