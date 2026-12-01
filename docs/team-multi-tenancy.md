# Team Multi-Tenancy Architecture (15+ Engineers on GKE Agent Sandbox)

When scaling `k8s-agent-sandbox-mcp` from a single workstation PoC to **15+ engineers**, two requirements collide if you rely on raw `kubeconfig` access:

1. **Strict Member Privacy:** Engineer A must **never** be able to list, read files from, or `exec` into Engineer B's sandbox pod.
2. **Shared Warm-Pool Efficiency:** In `kubernetes-sigs/agent-sandbox` (`v1beta1`), `SandboxClaim` and `SandboxWarmPool` must live in the same namespace. Giving 30 engineers 30 separate namespaces with `replicas: 2` each would waste 60 idle pods—whereas a **single shared warm pool** of 5–8 pods can serve 30+ engineers with sub-second checkout.

This document specifies the production **In-Cluster Streamable HTTP MCP Gateway** pattern that achieves **strict per-user isolation** on top of a **shared GKE `SandboxWarmPool`**—without distributing cluster `kubeconfig` credentials to engineer laptops.

---

## 1. High-Level Architecture

```mermaid
flowchart LR
    subgraph Laptops["Engineer Workstations (Zero Kubeconfig)"]
        DevA["Engineer A\n(agy / Claude Code)"]
        DevB["Engineer B\n(agy / Claude Code)"]
    end

    subgraph GCP["Google Cloud / GKE Standard"]
        IAP["Cloud IAP / OIDC Ingress\n(Google Workspace Auth)"]
        GW["k8s-agent-sandbox-mcp Gateway\n(Streamable HTTP + Tenant Guard)"]
        Pool["Shared SandboxWarmPool\n(5–8 Pre-Warmed gVisor Pods)"]
        PodA["Claimed Pod (Owner: alice@)\nruntimeClassName: gvisor"]
        PodB["Claimed Pod (Owner: bob@)\nruntimeClassName: gvisor"]
    end

    DevA -- "HTTPS + OIDC Bearer JWT" --> IAP
    DevB -- "HTTPS + OIDC Bearer JWT" --> IAP
    IAP -- "Verified X-Goog-IAP-JWT-Assertion" --> GW
    GW -- "Claims & Stamps Owner" --> Pool
    GW -- "K8s Exec (Allowed: alice@ == alice@)" --> PodA
    GW -. "403 Forbidden (alice@ != bob@)" .-> PodB
```

---

## 2. Five Layers of Privacy & Isolation

### Layer 1: Zero Direct Kubernetes Access for Engineers
- Engineers **do not** receive `pods/exec` or `sandboxclaims` RBAC permissions in GKE.
- Only the in-cluster `k8s-agent-sandbox-mcp` Gateway `ServiceAccount` (via Workload Identity / minimal `Role` in `sandbox-pool` namespace) can create `SandboxClaim`s and open `pods/exec` streams.
- Even if an engineer runs `kubectl` with their own Google Cloud credentials, the GKE API server denies direct pod listing and `exec` in `sandbox-pool`.

### Layer 2: Verified Cryptographic Identity (Google OIDC / Cloud IAP)
- Expose the MCP server over **MCP Streamable HTTP** (`https://sandbox-mcp.internal.example.com/mcp`) behind **Google Cloud Identity-Aware Proxy (IAP)** or an OIDC-validating Envoy/Gateway.
- On every MCP request, the gateway validates the signed JWT (`X-Goog-IAP-JWT-Assertion` or `Authorization: Bearer <id_token>`) against Google's JWKS keys and extracts the immutable `sub` + `email` claims (e.g. `alice@company.com`).
- **Never trust client-supplied headers** without cryptographic signature verification.

### Layer 3: Tenant-Scoped Claim Ownership (`owner-hash` Guard)
Every `SandboxClaim` created by the gateway is stamped at creation time with deterministic tenant metadata:

```yaml
metadata:
  name: mcp-sandbox-8f31c2a0
  namespace: sandbox-pool
  labels:
    app.kubernetes.io/managed-by: k8s-agent-sandbox-mcp
    sandbox.mcp/owner-hash: "9f86d081884c7d659a2feaa0c55ad015" # sha256(sub)[:32]
  annotations:
    sandbox.mcp/owner-email: "alice@company.com"
```

Before **any** operation (`sandbox_list`, `sandbox_exec`, `sandbox_read_file`, `sandbox_write_file`, `sandbox_list_files`, `sandbox_delete`):
1. **`sandbox_list`:** Always filters Kubernetes API queries with `label_selector="sandbox.mcp/owner-hash=<caller_hash>"`. Engineer A literally cannot see Engineer B's claims exist.
2. **Execution / File / Delete Calls:** `SandboxSessionManager.resolve(sandbox, caller_hash)` fetches the claim from cache/K8s and asserts:
   ```python
   if claim_labels.get("sandbox.mcp/owner-hash") != caller.owner_hash:
       raise PermissionError(f"Sandbox '{sandbox}' not found")  # Constant 404/deny prevents enumeration
   ```
   Returning `"not found"` rather than `"owned by bob@company.com"` prevents claim-name enumeration leaks.

### Layer 4: Pod-to-Pod Network Isolation (`NetworkPolicy`)
Even if Engineer A writes code *inside* their sandbox pod that scans the `10.x.x.x` Pod CIDR trying to reach Engineer B's pod:
- `SandboxTemplate` sets `networkPolicyManagement: Managed` (default in `agent-sandbox` `v1.0.12`).
- On GKE Dataplane V2, the controller enforces:
  - **Ingress:** Denied from all other sandbox pods.
  - **Egress:** Allowed only to public internet (blocks `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.169.254` metadata server, and cluster DNS/services).

### Layer 5: Kernel & Filesystem Isolation (`gVisor` + Ephemeral Storage)
- Every pod runs with `runtimeClassName: gvisor` (`runsc` user-space kernel), preventing container escape or shared-kernel side channels when two engineers' pods are bin-packed onto the same GKE node.
- `/workspace` uses an ephemeral `emptyDir` (`sizeLimit: 4Gi`) or per-claim PVC that is garbage-collected via `ownerReferences` + `shutdownPolicy: Delete` the moment the `SandboxClaim` is deleted or expires.
- Warm pods are **never recycled back into the pool** after being claimed—once claimed and used by Engineer A, deleting the claim **terminates** that pod permanently while `SandboxWarmPool` provisions a brand-new clean pod.

---

## 3. Sizing & Cost Formula for 15–50 Engineers

Because warm pods are shared across time zones and active coding bursts:

| Metric | Recommended Setting (15–30 Engineers) | Why |
|---|---|---|
| `SandboxWarmPool.spec.replicas` | **`5`** (scale to `0` off-hours via CronJob/HPA) | Keeps 5 instant-checkout spares ready at all times without paying for 30 idle pods. |
| Per-User Concurrent Claim Quota | **`max_claims_per_user = 3`** | Enforced in the gateway before `create_claim` so one runaway agent loop cannot exhaust the cluster. |
| `lifecycle.shutdownTime` (Hard TTL) | **`3600s`–`7200s` (1–2 hours)** | Guarantees forgotten claims self-destruct even if an engineer closes their laptop mid-session. |
| GKE Image Streaming | **Enabled on node pool** | Cold-starts when all 5 warm pods are taken drop from ~25s to ~2–3s. |
| Node Pool Machine Type | Spot/Preemptible `e2-standard-8` (`--sandbox type=gvisor`) | Ephemeral sandboxes tolerate Spot preemption gracefully while cutting compute cost by 60–80%. |

---

## 4. Client Configuration for Engineers (Zero Cluster Setup)

With the gateway deployed, onboarding a new engineer requires **no `kubectl`, no `gcloud` cluster credentials, and no Docker**:

```bash
# Antigravity CLI (HTTP MCP transport)
agy mcp add \
  --header "Authorization: Bearer $(gcloud auth print-identity-token)" \
  computer-control \
  https://sandbox-mcp.internal.example.com/mcp
```

*(Or use a tiny local token-refresh helper / IAP proxy so expired 1-hour OIDC tokens rotate seamlessly.)*

---

## 5. Alternative for Smaller Teams (<15 Engineers): Namespace-per-User

If you prefer **zero gateway infrastructure** and want engineers to run `k8s-agent-sandbox-mcp` locally over `stdio`:
- Provision one namespace per engineer (`sandbox-alice`, `sandbox-bob`) with a `RoleBinding` granting `sandboxclaims` + `pods/exec` **only** to that engineer's Google Workspace email in their own namespace.
- Set `SANDBOX_NAMESPACE=sandbox-<username>` and `SandboxWarmPool.spec.replicas: 0` (relying on GKE Image Streaming cold-starts) or `1`.
- Kubernetes RBAC natively returns `403 Forbidden` on any cross-namespace access attempt.
