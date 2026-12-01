# `kubernetes-sigs/agent-sandbox` Ground-Truth Research

**Upstream Version Verified:** `v1.0.12` (commit `8d3ab5e` on `main`, cloned to `/tmp/agent-sandbox`)  
**Local Cluster Verified:** `kind` `v0.33.0` (`kindest/node:v1.37.0`), `kubectl` `v1.37.3`, cluster `agent-sandbox-dev`  
**Controller Image:** `registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.12` with args `["--leader-elect=true", "--extensions"]`

> **API Version Note:** The `v1alpha1` API was removed in `v1.0.0`. All four CRDs in `v1.0.12` serve and store **`v1beta1` only**.

---

## 1. Installation & Cluster Topology

Upstream publishes three release manifests per release (`https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.12/`):
- `sandbox.yaml` — core `Sandbox` CRD + controller (`--leader-elect=true`).
- `extensions.yaml` — extensions CRDs + controller (`--extensions`).
- `sandbox-with-extensions.yaml` — collision-free combined bundle (kustomized from `k8s/kustomization.yaml`), recommended for single-step install:
  ```bash
  kubectl apply -f https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.12/sandbox-with-extensions.yaml
  ```

Installed resources in `agent-sandbox-system`:
- `Deployment/agent-sandbox-controller` (1 replica, `ServiceAccount/agent-sandbox-controller`, `ClusterRole` + `ClusterRoleBinding` for core & extensions, optional `ConfigMap/agent-sandbox-config` mounted at `/etc/sandbox-config`).

---

## 2. CRD Reference (`v1beta1`)

All four resources are **Namespaced**.

| Kind | API Group | Version | Plural | Singular | Short Name | Scope |
|---|---|---|---|---|---|---|
| `Sandbox` | `agents.x-k8s.io` | `v1beta1` | `sandboxes` | `sandbox` | `sandbox` | Namespaced |
| `SandboxTemplate` | `extensions.agents.x-k8s.io` | `v1beta1` | `sandboxtemplates` | `sandboxtemplate` | `sandboxtemplate` | Namespaced |
| `SandboxWarmPool` | `extensions.agents.x-k8s.io` | `v1beta1` | `sandboxwarmpools` | `sandboxwarmpool` | `swp` | Namespaced |
| `SandboxClaim` | `extensions.agents.x-k8s.io` | `v1beta1` | `sandboxclaims` | `sandboxclaim` | `sandboxclaim` | Namespaced |

### 2.1 `Sandbox` (`agents.x-k8s.io/v1beta1`)

Manages a single stateful Pod (and optional headless Service + PVCs) with a stable identity.

**`spec` fields:**
- `podTemplate` *(required)*:
  - `metadata`: `{ labels?: map[string]string, annotations?: map[string]string }`
  - `spec`: standard `corev1.PodSpec`
- `volumeClaimTemplates` *(optional, immutable after creation, max 128)*: list of `{ metadata: { name, labels?, annotations? }, spec: PersistentVolumeClaimSpec }`. PVCs are named `<template-name>-<sandbox-name>` and owned by the `Sandbox`.
- `service` *(optional `bool`)*: `true` creates a headless Service (requires `metadata.name` <= 63 chars); `false` disables/removes it; unset preserves pre-existing Services without creating new ones.
- `failedPodPolicy` *(optional, default `"Retain"`)*: `"Retain"` | `"Recreate"` (exponential backoff 5s..5m).
- `operatingMode` *(optional, default `"Running"`)*: `"Running"` | `"Suspended"`. Setting `"Suspended"` terminates the backing Pod while keeping the `Sandbox` and its PVCs; setting `"Running"` recreates the Pod.
- `shutdownTime` *(optional RFC3339 date-time)*: absolute expiry time.
- `shutdownPolicy` *(optional, default `"Retain"`)*: `"Retain"` (keeps `Sandbox` with `Ready=False, reason=SandboxExpired` after deleting Pod/Service) | `"Delete"` (deletes `Sandbox` on expiry).

**`status` fields:**
- `conditions`: standard `metav1.Condition[]` with types:
  - `Ready`: `True` (`DependenciesReady`) when Pod is `Running` + `Ready` with an IP (and Service exists if requested). `False` reasons include `DependenciesNotReady`, `SandboxSuspended`, `PodTerminating`, `PodSucceeded`, `PodFailed`, `SandboxExpired`, `MultiplePods`, `InvalidConfiguration`, `ReconcilerError`.
  - `PodScheduled`: mirrors Pod's `PodScheduled`, or `False` with `PodAbsent` / `PodTerminating` / `SandboxExpired`.
  - `Suspended`: `True` (`PodTerminated`) or `False` (`NotSuspended`, `PodTerminating`, `PodNotOwned`, `PodStateUnknown`).
  - `Finished`: absent until Pod reaches `Succeeded` (`PodSucceeded`) or `Failed` (`PodFailed`), then `True` (or `False` `NotFinished` if restarted).
- `podIPs`: `[]string` (cleared when Pod absent/suspended).
- `nodeName`: `string` (cleared when Pod absent/suspended).
- `service`: `string` (headless Service name, if any).
- `serviceFQDN`: `string` (e.g. `<name>.<ns>.svc.cluster.local`).
- `selector`: `string` (e.g. `agents.x-k8s.io/sandbox-name-hash=<hash>`).

### 2.2 `SandboxTemplate` (`extensions.agents.x-k8s.io/v1beta1`)

Admin-owned reusable blueprint for `Sandbox` creation. Has `spec` only (no `status` subresource).

**`spec` fields:**
- Inline `SandboxBlueprint`: `podTemplate` *(required)*, `volumeClaimTemplates`, `service`, `failedPodPolicy`.
  - **Security default:** When provisioned via `SandboxTemplate`, if `podTemplate.spec.automountServiceAccountToken` is unset, the controller defaults it to `false`.
- `networkPolicyManagement` *(optional, default `"Managed"`)*: `"Managed"` | `"Unmanaged"`.
  - When `"Managed"` and `networkPolicy` is omitted, the controller creates a shared `NetworkPolicy` (`<template>-network-policy`) matching `agents.x-k8s.io/sandbox-template-ref-hash=<hash>`, allowing ingress only from `sandbox-router` and egress only to public internet (blocking RFC1918 / metadata IPs), and injects `dnsPolicy: None` with public nameservers (`8.8.8.8`, `1.1.1.1`) into the Pod spec.
- `networkPolicy` *(optional)*: `{ ingress?: NetworkPolicyIngressRule[], egress?: NetworkPolicyEgressRule[] }`. Empty list = default deny.
- `envVarsInjectionPolicy` *(optional, default `"Disallowed"`)*: `"Disallowed"` | `"Allowed"` | `"Overrides"`.
- `volumeClaimTemplatesPolicy` *(optional, default `"Disallowed"`)*: `"Disallowed"` | `"Allowed"` | `"Overrides"`.

### 2.3 `SandboxWarmPool` (`extensions.agents.x-k8s.io/v1beta1`)

Pre-provisions warm `Sandbox` instances from a `SandboxTemplate`. Supports `/scale` subresource.

**`spec` fields:**
- `sandboxTemplateRef` *(required)*: `{ name: string }`.
- `replicas` *(optional `int32 >= 0`, default `1`)*: desired unclaimed warm `Sandbox` count.
- `updateStrategy` *(optional)*: `{ type: "OnReplenish" | "Recreate" }` (default `"OnReplenish"`). `"Recreate"` immediately deletes stale unclaimed sandboxes when the template's `SandboxBlueprint` changes.
- `readinessGracePeriodSeconds` *(optional `int32 >= 30`, controller default `300`)*: replaces stuck non-Ready pool members (excluding unschedulable/gated Pods).

**`status` fields:**
- `replicas`: `int32`
- `readyReplicas`: `int32`
- `selector`: `string` (label selector for pool pods)
- `observedGeneration`: `int64`

### 2.4 `SandboxClaim` (`extensions.agents.x-k8s.io/v1beta1`)

User-facing checkout request that adopts a warm `Sandbox` from a `SandboxWarmPool` (or cold-starts one if pool empty or `env` / `volumeClaimTemplates` are specified on the claim).

**`spec` fields:**
- `warmPoolRef` *(required)*: `{ name: string }`.
- `lifecycle` *(optional)*:
  - `shutdownTime` *(optional RFC3339)*: claim expiry timestamp (not propagated to `Sandbox`; claim controller deletes `Sandbox` on expiry).
  - `ttlSecondsAfterFinished` *(optional `int32 >= 0`)*: expiry delay after `Finished` condition transitions.
  - `shutdownPolicy` *(optional, default `"Retain"`)*: `"Retain"` | `"Delete"` | `"DeleteForeground"`.
- `additionalPodMetadata` *(optional)*: `{ labels?: map[string]string, annotations?: map[string]string }` propagated onto the Pod. Label keys must match the controller's `allowed-label-domains` allowlist (default `sandbox.users.io`).
- `env` *(optional `[]EnvVar`)*: `[{ name, value, containerName? }]`. Forces cold-start from the template; rejected unless template sets `envVarsInjectionPolicy` to `Allowed`/`Overrides`.
- `volumeClaimTemplates` *(optional, max 128)*: forces cold-start; governed by template `volumeClaimTemplatesPolicy`.

**`status` fields:**
- `conditions`: `Ready` condition forwarded from the bound `Sandbox` (or claim-level error).
  - Transient `Ready=False` reasons: `AdoptionPending`, `SandboxMissing`, `SandboxNotReady`, `ReconcilerError`, `PodTerminating`.
  - Terminal `Ready=False` reasons (controller stops retrying): `InvalidMetadata`, `EnvVarsInjectionRejected`, `VolumeClaimTemplatesError`, `TemplateNotFound`, `WarmPoolNotFound`, `ClaimExpired`, `SandboxExpired`, `InvalidConfiguration`, `PodFailed`, `PodSucceeded`.
- `sandbox`:
  - `name`: `string` — **the adopted `Sandbox` name (differs from `SandboxClaim.metadata.name` on warm-pool adoption)**.
  - `podIPs`: `[]string`
  - `serviceFQDN`: `string`

**Key Labels & Annotations (observed live on `agent-sandbox-dev`):**
- On `SandboxClaim`:
  - `metadata.annotations["agents.x-k8s.io/sandbox-name"]`: bound `Sandbox` name
  - `metadata.annotations["agents.x-k8s.io/controller-first-observed-at"]`, `agents.x-k8s.io/claim-first-ready-at`
- On bound `Sandbox`:
  - `metadata.ownerReferences[0]`: `kind: SandboxClaim`, `name: smoke-test-claim`, `controller: true`
  - `metadata.labels["agents.x-k8s.io/claim-uid"]`: claim UID
  - `metadata.labels["agents.x-k8s.io/launch-type"]`: `"warm"` (or `"cold"`)
  - `metadata.labels["agents.x-k8s.io/sandbox-template-ref-hash"]`: template hash
  - `status.selector`: `"agents.x-k8s.io/sandbox-name-hash=<hash>"`
- On backing `Pod`:
  - `metadata.name`: matches `Sandbox.metadata.name` (e.g. `python-sandbox-warmpool-t6tsj`)
  - `metadata.ownerReferences[0]`: `kind: Sandbox`, `name: python-sandbox-warmpool-t6tsj`, `controller: true`
  - `metadata.annotations["agents.x-k8s.io/claim-name"]`: `"smoke-test-claim"`
  - `metadata.labels["agents.x-k8s.io/claim-uid"]`: claim UID
  - `metadata.labels["agents.x-k8s.io/sandbox-name-hash"]`: sandbox name hash

---

## 3. Smoke-Test Observations (`manifests/smoke-test/`)

Smoke-test manifests applied to `kind-agent-sandbox-dev`:
- `manifests/smoke-test/sandbox-template.yaml` (`python-sandbox-template`, `python:3.12-slim`, `command: ["sleep", "infinity"]`, `workingDir: /workspace`, `emptyDir` mounted at `/workspace`)
- `manifests/smoke-test/sandbox-warmpool.yaml` (`python-sandbox-warmpool`, `replicas: 1`)
- `manifests/smoke-test/sandbox-claim.yaml` (`smoke-test-claim`, `shutdownPolicy: Delete`)

Observed behavior:
1. WarmPool created `Sandbox/python-sandbox-warmpool-t6tsj` and `Pod/python-sandbox-warmpool-t6tsj` (Ready in 9s), plus `NetworkPolicy/python-sandbox-template-network-policy`.
2. Applying `SandboxClaim/smoke-test-claim` immediately adopted `python-sandbox-warmpool-t6tsj` (`status.conditions[Ready]=True`, `status.sandbox.name="python-sandbox-warmpool-t6tsj"`, `status.sandbox.podIPs=["10.244.0.6"]`), while the WarmPool replenished a new spare (`python-sandbox-warmpool-9c9dw`).
3. `kubectl exec python-sandbox-warmpool-t6tsj -c sandbox -- bash -c '...'` returned `/workspace`, `Python 3.12.16`.
4. Tar stream in (`tar -cf - ... | kubectl exec -i ... -- tar -xf - -C /workspace`) and tar stream out (`kubectl exec ... -- tar -cf - -C /workspace ... | tar -xf - ...`) round-tripped cleanly with zero diff.
5. Deleting `SandboxClaim/smoke-test-claim` garbage-collected `Sandbox/python-sandbox-warmpool-t6tsj` and `Pod/python-sandbox-warmpool-t6tsj`.

---

## 4. Programmatic Flow for a Host-Side Python Kubernetes Client

> **Dependency Warning:** Upstream `pyproject.toml` explicitly pins `kubernetes!=36.0.0` (version `36.0.0` drops the in-cluster service account token).

### Step 1: Load Config & Initialize API Clients
```python
from kubernetes import client, config, watch
from kubernetes.stream import stream

try:
    config.load_incluster_config()
except config.ConfigException:
    config.load_kube_config()  # honors KUBECONFIG or ~/.kube/config

custom_api = client.CustomObjectsApi()
core_v1 = client.CoreV1Api()
```

### Step 2: Create a `SandboxClaim`
```python
CLAIM_GROUP = "extensions.agents.x-k8s.io"
CLAIM_VERSION = "v1beta1"
CLAIM_PLURAL = "sandboxclaims"

claim_manifest = {
    "apiVersion": f"{CLAIM_GROUP}/{CLAIM_VERSION}",
    "kind": "SandboxClaim",
    "metadata": {
        "name": claim_name,
        "namespace": namespace,
        "labels": {"agents.x-k8s.io/created-by": "k8s-agent-sandbox-mcp"},
    },
    "spec": {
        "warmPoolRef": {"name": warmpool_name},
        "lifecycle": {
            "shutdownPolicy": "Delete",
            # optional: "shutdownTime": "2026-12-01T23:59:59Z"
        },
    },
}
created = custom_api.create_namespaced_custom_object(
    group=CLAIM_GROUP,
    version=CLAIM_VERSION,
    namespace=namespace,
    plural=CLAIM_PLURAL,
    body=claim_manifest,
)
rv = created["metadata"]["resourceVersion"]
claim_uid = created["metadata"]["uid"]
```

### Step 3: Watch / Wait Until `SandboxClaim` Is Ready
Use `watch.Watch().stream` with `field_selector=f"metadata.name={claim_name}"` starting from `rv` (or `"0"` on `410 Gone` so the apiserver serves from the watch cache rather than an etcd quorum read):
- Check `status.conditions` for `type == "Ready"` and `status == "True"` (optionally verify `observedGeneration == metadata.generation`).
- Fail fast if `Ready == "False"` with a terminal reason (`TemplateNotFound`, `WarmPoolNotFound`, `InvalidMetadata`, `EnvVarsInjectionRejected`, `VolumeClaimTemplatesError`, `ClaimExpired`, `SandboxExpired`, `InvalidConfiguration`, `PodFailed`, `PodSucceeded`).
- Read `sandbox_name = status["sandbox"]["name"]`.

### Step 4: Resolve Target `Pod` Name and Container Name
1. **Pod name:** In current `v1beta1`, the controller creates the backing `Pod` with the same name as the `Sandbox` (`pod_name = sandbox_name`). For full compatibility with legacy/adopted Sandboxes:
   - Fetch `Sandbox` (`agents.x-k8s.io/v1beta1`, plural `sandboxes`, `name=sandbox_name`).
   - Check `sandbox["metadata"].get("annotations", {}).get("agents.x-k8s.io/pod-name")` — if present and non-empty, use it; else use `sandbox_name`.
   - Alternatively, list Pods using `label_selector=sandbox["status"]["selector"]` (`agents.x-k8s.io/sandbox-name-hash=<hash>`).
2. **Container name:** Read `pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)` and use `pod.spec.containers[0].name` (or an explicit configured name like `"sandbox"`). Verify `pod.status.phase == "Running"`.

### Step 5: Execute Commands & Stream Files (`tar`) via Kubernetes Exec API
- **Command execution (`kubernetes.stream.stream`):**
  ```python
  resp = stream(
      core_v1.connect_get_namespaced_pod_exec,
      pod_name,
      namespace,
      container=container_name,
      command=["/bin/bash", "-lc", cmd],
      stderr=True,
      stdin=False,
      stdout=True,
      tty=False,
      _preload_content=False,
  )
  # Read resp.read_stdout() / resp.read_stderr() until not resp.is_open();
  # resp.returncode gives exit code after resp.run_forever() / close.
  ```
- **Streaming files IN (`tar` to container stdin):**
  1. Build an in-memory tar archive (`io.BytesIO` + `tarfile.open(fileobj=buf, mode="w")`).
  2. Open `exec` with `command=["tar", "-xf", "-", "-C", dest_dir]`, `stdin=True, stdout=True, stderr=True, tty=False, _preload_content=False`.
  3. Write tar bytes in binary chunks via `resp.write_stdin(chunk)` (note: `kubernetes.stream` `WSClient` accepts `bytes` on `write_stdin`), close stdin (`resp.write_stdin("")` or closing channel/EOF depending on client version — or run `kubectl exec -i <pod> -c <container> -- tar -xf - -C <dest_dir>` if clean stdin EOF is needed, since `kubernetes` Python WSClient notoriously lacks a clean half-close stdin EOF frame without custom websocket frame handling unless wrapped in base64 or `kubectl exec -i`!).
     > **Important Python `kubernetes.stream` caveat:** Kubernetes SPDY/WebSocket `v4.channel.k8s.io` only added clean stdin EOF close in `v5.channel.k8s.io` (newer Kubernetes / `kubectl`). In `kubernetes` Python `WSClient`, `tar -xf -` over `write_stdin` can hang waiting for EOF unless the `tar` command exits on its own or you pass `v5` close/base64-decode or shell out to `kubectl exec -i`. For large binary tar streams in Python, shelling out to `kubectl exec -i <pod> -c <container> -- tar -xf - -C <dest_dir>` (or `kubectl cp`) handles stdin EOF cleanly out of the box.
- **Streaming files OUT (`tar` from container stdout):**
  - Open `exec` with `command=["tar", "-cf", "-", "-C", src_dir, rel_path]`, `stdin=False, stdout=True, stderr=True, _preload_content=False` (or `kubectl exec <pod> -c <container> -- tar -cf - ...`), collect stdout bytes (`STDOUT_CHANNEL = 1`), and extract with `tarfile.open(fileobj=io.BytesIO(data), mode="r:")`.

### Step 6: Delete the `SandboxClaim`
```python
from kubernetes.client.rest import ApiException

try:
    custom_api.delete_namespaced_custom_object(
        group=CLAIM_GROUP,
        version=CLAIM_VERSION,
        namespace=namespace,
        plural=CLAIM_PLURAL,
        name=claim_name,
        body=client.V1DeleteOptions(
            preconditions=client.V1Preconditions(uid=claim_uid)
        ),
    )
except ApiException as e:
    if e.status != 404:
        raise
```
Because the `Sandbox` has an `ownerReference` pointing to the `SandboxClaim` (`blockOwnerDeletion: true`), deleting the `SandboxClaim` triggers Kubernetes garbage collection of the `Sandbox` and its `Pod` (and any Sandbox-owned PVCs), while `SandboxWarmPool` replenishes a new warm spare.

---

## 5. Upstream Python SDK & MCP Examples

1. **Python SDK (`clients/python/agentic-sandbox-client/`, PyPI `k8s-agent-sandbox`):**
   - `SandboxClient` / `AsyncSandboxClient` manage `SandboxClaim` creation, watch-based readiness (`K8sHelper.wait_for_claim_ready`), suspend/resume (`patch_sandbox_operating_mode`), and cleanup (`atexit` + `enable_auto_cleanup` SIGTERM handler).
   - **Connectivity modes:** Gateway API (`SandboxGatewayConnectionConfig`), Local Tunnel via `kubectl port-forward` to `sandbox-router-svc` (`SandboxLocalTunnelConnectionConfig`), In-Cluster direct to Pod IP / Service FQDN (`SandboxInClusterConnectionConfig`), and Direct URL (`SandboxDirectConnectionConfig`).
   - **Runtime assumption:** Assumes either `sandboxd` (Go daemon exposing gRPC `ProcessService` + HTTP `/v1/health`, `/v1/metadata`, file endpoints) or the legacy FastAPI `python-runtime` runs inside the sandbox container, routed via `sandbox-router`.
   - **Contrast with `kubectl exec` / K8s Exec API:** Using K8s Exec API directly from a host-side MCP server requires **no `sandbox-router`, no `Gateway`, no `sandboxd` baked into the image**, and works with any minimal container image containing a shell/`tar` (like `python:3.12-slim`).

2. **`examples/mcp-server-sandbox/`:**
   - Runs FastMCP *inside* the sandbox Pod (`python:3.11-slim`) and uses `kubectl exec -i <pod> -- python3 -u /app/mcp_server.py` as the MCP stdio transport from the host, plus `kubectl cp` for host file retrieval and `spec.operatingMode: Suspended/Running` for PVC persistence testing.
   - Notes latency tradeoff: every request hops `kubectl exec` → `kube-apiserver` → `kubelet` → container.

3. **`examples/router-scoped-mcp-sandbox/`:**
   - Runs FastMCP with `streamable-http` inside the sandbox behind `sandbox-router --authz-mode=scoped-token` using HMAC tokens scoped to `(namespace, name)`.

4. **`examples/warmpool-quickstart/` & `examples/openclaw-gvisor-sandbox/`:**
   - Reference `SandboxTemplate` + `SandboxWarmPool` + `SandboxClaim` layouts for `kind` and GKE (`gVisor` + hardened securityContext + `NetworkPolicy`).

---

## 6. Migration Delta: `kind` → GKE Agent Sandbox

| Area | `kind` (`agent-sandbox-dev`) | GKE Agent Sandbox |
|---|---|---|
| **Pod Isolation Runtime** | Omit `runtimeClassName` (default `runc`) | Set `spec.podTemplate.spec.runtimeClassName: gvisor` and run on a GKE Sandbox node pool (`--sandbox type=gvisor`, GKE Standard mode; note gVisor does not support GPUs). |
| **Pod Traffic / Port-Forward** | `kubectl port-forward` works on `runc` | **`kubectl port-forward` does NOT work under gVisor** (confirmed in `README.md` and `examples/openclaw-gvisor-sandbox/README.md`). **`kubectl exec` / K8s Exec API DOES work under gVisor**; for HTTP traffic use `sandbox-router` + Gateway/LoadBalancer or IAP tunnel. |
| **StorageClass (PVCs)** | `standard` (`rancher.io/local-path`) | `standard-rwo` / `premium-rwo` (or cluster-configured `storageClassName`) in `volumeClaimTemplates`. |
| **Container Images** | `kind load docker-image` or Docker Hub | Push custom images to Artifact Registry (`<region>-docker.pkg.dev/...`); configure Workload Identity / IAM `roles/artifactregistry.reader` on node SA. |
| **NetworkPolicy & DNS** | Default `kindnet` may not enforce `NetworkPolicy` | GKE Dataplane V2 / Calico enforces `NetworkPolicy`. With default `networkPolicyManagement: Managed`, controller applies strict egress (public internet only, blocks RFC1918/metadata) + `dnsPolicy: None` (`8.8.8.8`, `1.1.1.1`). If sandboxes must reach cluster-internal services or private LLM endpoints, configure `spec.networkPolicy` + `dnsPolicy: ClusterFirst` or set `networkPolicyManagement: Unmanaged`. |
| **Security Context** | Optional on local dev | Set `runAsNonRoot: true`, explicit `runAsUser`/`runAsGroup`/`fsGroup`, `allowPrivilegeEscalation: false`, `capabilities: { drop: ["ALL"] }`. (`automountServiceAccountToken: false` is already defaulted by `SandboxTemplate`.) |
| **WarmPool Tuning** | `readinessGracePeriodSeconds` default 300s | Keep `readinessGracePeriodSeconds` >= 30s (tune higher for large images or gVisor cold starts); consider APF insulation (`docs/apf-insulation.md`) for high claim rates. |
