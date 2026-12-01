# RFC: Internal Autonomous Coding Platform ("DIY Devin" on GKE Agent Sandbox)

**Target Organization Size:** 15–50+ Engineers  
**Core Stack:** Slack / GitHub Webhooks · Stateless Agent Orchestrator · `k8s-agent-sandbox-mcp` · GKE Agent Sandbox (`gVisor` + `SandboxWarmPool` + `Suspended` PVCs) · Ephemeral App Preview Environments

---

## 1. Problem & Motivation

Engineering teams of 15+ developers want asynchronous, autonomous coding workflows—tagging `@agent` in Slack or on a GitHub PR to reproduce bugs, write fixes, deploy to a full-stack ephemeral preview environment, verify with browser/API tests, and return a ready-to-review PR.

Commercial SaaS agents (e.g., Devin) solve this UX well, but introduce three blockers at team scale:
1. **Prohibitive Seat/Compute Pricing:** $500+/seat/month (or steep ACU markups) mostly pays for hosted cloud VMs and Slack/GitHub glue on top of the same frontier LLMs (Claude / Gemini).
2. **Disconnected from Internal Preview Environments:** SaaS VMs live outside your VPC and cannot cleanly deploy to or test against internal **Ephemeral App Sandboxes** (microservices, seeded databases, internal queues).
3. **Security & Credential Blast Radius:** Giving a third-party cloud VM broad GitHub tokens, internal package registry keys, and cluster deployment credentials creates an unacceptable security boundary.

**Goal:** Build a self-hosted, zero-trust autonomous agent platform on GKE by combining **lightweight GKE Agent Sandboxes** (the agent's isolated "devbox") with your existing **Ephemeral App Sandboxes** (the full-stack "staging preview")—for **~$50–$90/month in Spot GKE compute** plus raw LLM API usage.

---

## 2. Core Architectural Insight: Two Sandboxes, Two Jobs

Do **not** cram your entire microservice stack + databases inside the coding agent's container. Split the **Devbox** from the **App Preview Environment**:

| Dimension | 1. GKE Agent Sandbox (`agent-sandbox`) | 2. Ephemeral App Sandbox (Existing Preview Env) |
|---|---|---|
| **Mental Model** | **The Engineer's Laptop / Devbox** | **The PR Staging Cluster** |
| **Contents** | Git checkout, language toolchains (`uv`, `pnpm`, `go`), linters, unit test runners, headless Chromium + Playwright | Full microservice topology, seeded Postgres/Redis, message brokers, preview Ingress (`https://pr-412.preview.internal`) |
| **Boot Time** | **`< 1s`** (checked out from `SandboxWarmPool`) | **1–3 min** (Helm / ArgoCD / Preview controller rollout) |
| **Isolation** | Kernel-isolated (`runtimeClassName: gvisor`), zero K8s tokens | Namespace / vCluster isolation |
| **Idle Cost** | **`$0` CPU/RAM** via `operatingMode: Suspended` (PVC retained) | Auto-scaled down / TTL garbage-collected when PR closes |

### How They Work Together
The agent writes code and runs fast unit tests/linters inside its **Agent Sandbox**, calls a scoped **Orchestrator Broker tool** (`preview_deploy_branch`) to update the **Ephemeral App Sandbox**, and then runs **Playwright / API integration tests** from the Agent Sandbox against `https://pr-412.preview.internal`!

---

## 3. End-to-End Platform Architecture

```mermaid
flowchart TB
    subgraph Triggers["1. Collaboration & Trigger Plane"]
        Slack["Slack (@agent in #bugs / #incidents)"]
        GHWebhook["GitHub Webhooks (@agent PR review / CI fail)"]
        DevCLI["Engineer CLI (agy / Claude Code)"]
    end

    subgraph ControlPlane["2. Trusted Orchestration Plane (GKE: agent-control-plane ns)"]
        Router["Event Router & Thread Store\n(Maps Slack thread_ts / PR # ↔ SandboxClaim)"]
        Runner["Stateless Agent Worker Loop\n(Holds Claude / Gemini API Keys)"]
        Broker["Scoped Credential & Preview Broker\n• Mints 1h single-repo GitHub App token\n• Triggers Ephemeral App Deploys\n• Queries read-only Prod Logs/Sentry"]
        MCP["k8s-agent-sandbox-mcp Gateway\n(K8s Exec API + Tenant Guard)"]
    end

    subgraph ExecPlane["3. Isolated Execution Plane (GKE: agent-sandboxes ns)"]
        WarmPool["SandboxWarmPool (5 Warm gVisor Pods)\nGolden Toolchain + Playwright Image"]
        SandboxPod["Claimed Agent Sandbox Pod\nruntimeClassName: gvisor\n/workspace PVC (Suspend/Resume)"]
    end

    subgraph PreviewPlane["4. Full-Stack Verification Plane (GKE: preview-* ns)"]
        AppEnv["Ephemeral App Sandbox\nFull App Deps + Postgres + Redis\nhttps://pr-412.preview.internal"]
    end

    Slack --> Router
    GHWebhook --> Router
    Router --> Runner
    DevCLI -- "OIDC JWT + Streamable HTTP" --> MCP

    Runner -- "Tool Calls: exec / read / write" --> MCP
    Runner -- "Tool Calls: git / PR / deploy_preview" --> Broker
    MCP -- "K8s Exec Stream (No port-forward)" --> SandboxPod
    WarmPool -. "Sub-second adoption" .-> SandboxPod
    Broker -- "Triggers Helm / Argo / CI deploy" --> AppEnv
    SandboxPod -- "Allowlisted HTTPS :443 only\n(Playwright + API E2E tests)" --> AppEnv
```

---

## 4. Primary Team Workflows

### Workflow A: Slack `@agent` → Fix → Ephemeral Preview → Verified Draft PR

```mermaid
sequenceDiagram
    actor Eng as Engineer / PM (Slack)
    participant Orch as Agent Orchestrator
    participant GH as GitHub App / Repo
    participant SB as GKE Agent Sandbox (gVisor)
    participant App as Ephemeral App Sandbox

    Eng->>Orch: "@agent in payments-api, fix null-coupon 500 (#Sentry-882), deploy preview & verify"
    Orch->>SB: Claim warm Sandbox (bind to slack_thread_ts)
    Orch->>GH: Mint 1h single-repo token (payments-api)
    Orch->>SB: Clone repo & create branch fix/null-coupon-882
    loop Autonomous Edit & Unit Test Loop
        Orch->>SB: sandbox_read_file / sandbox_write_file / sandbox_exec("pytest")
        SB-->>Orch: Unit tests green
    end
    Orch->>SB: git push origin fix/null-coupon-882
    Orch->>App: preview_deploy_branch(repo="payments-api", branch="fix/null-coupon-882")
    App-->>Orch: Ready at https://pr-412.preview.internal
    Orch->>SB: sandbox_exec("playwright test e2e/checkout.spec.ts")
    SB-->>Orch: Pass + checkout_verified.png (via sandbox_read_file base64)
    Orch->>GH: Open Draft PR #412 (attach screenshot & root-cause summary)
    Orch->>Eng: Reply in Slack thread: Draft PR #412 + Preview URL + Screenshot
    Note over Orch,SB: After 10m idle: patch Sandbox operatingMode="Suspended" ($0 CPU, PVC kept)
    Eng->>Orch: (3 hours later in same thread) "@agent also handle whitespace-only strings"
    Orch->>SB: Patch Sandbox operatingMode="Running" (wakes same PVC in ~2s!)
    Orch->>SB: Incremental edit + test + push + update Preview
    Orch->>Eng: "Updated PR #412 and verified on preview!"
```

### Workflow B: GitHub PR Review Finisher (`@agent` on PR Comments)
1. Reviewer leaves comments on PR #412 and writes `@agent address review comments`.
2. GitHub webhook hits the **Event Router**, which looks up (or resumes) the `SandboxClaim` mapped to `(repo, pr=412)`.
3. Orchestrator feeds PR diff + review comments into the LLM loop, applies edits via `k8s-agent-sandbox-mcp`, runs tests, pushes a clean commit, and replies on the PR comment thread.

### Workflow C: `#incidents` First-Responder Triage (Read-Only Mode)
1. Alertmanager / PagerDuty posts an alert into `#incidents`.
2. Orchestrator claims a warm sandbox, checks out `main` (read-only), and grants the LLM **read-only observability tools** (Sentry stacktrace, Loki/Cloud Logging query, recent deployments list).
3. Within 60 seconds—before the on-call engineer opens their laptop—the agent posts a thread reply identifying the suspect commit, file/line number, and suggested rollback or hotfix PR button.

### Workflow D: Parallel Multi-Repo Migrations
1. Platform engineer triggers a batch job: *"Upgrade internal auth middleware `v2 -> v3` across 14 services."*
2. Orchestrator claims **14 GKE Agent Sandboxes in parallel**, runs tests independently in isolated `gVisor` pods, and opens 14 consistent Draft PRs.

---

## 5. Security & Zero-Trust Boundaries

> **Golden Rule:** Assume prompt injection or malicious test dependencies *can* execute arbitrary shell commands inside the Agent Sandbox pod. Design so a compromised sandbox pod has **zero lateral movement and zero high-value secrets**.

### 5.1 What Lives Where

| Credential / Capability | Inside Agent Sandbox Pod? | Where It Lives & How It Is Scoped |
|---|---|---|
| **Claude / Gemini API Keys** | **NEVER** | Held strictly in the `Agent Orchestrator` deployment. |
| **Slack Bot Token** | **NEVER** | Held strictly in the `Agent Orchestrator` deployment. |
| **Kubernetes ServiceAccount Token** | **NEVER** | `automountServiceAccountToken: false` enforced by `SandboxTemplate`. |
| **Cluster / Preview Deploy Credentials** | **NEVER** | Orchestrator exposes a high-level `preview_deploy_branch(repo, branch)` tool; sandbox never touches Helm/Argo/K8s APIs. |
| **GitHub App Private Key** | **NEVER** | Held in Orchestrator (Secret Manager). Orchestrator mints a **1-hour, single-repo installation token** (`contents:write` on feature branches only; `main` protected by GitHub Rulesets) or proxies `git push` from outside the pod. |
| **Internal Package Registries (Artifact Registry / npm)** | Read-only short-lived token | Optional 1-hour read-only registry token if private internal libraries must be installed. |

### 5.2 Network Policy: Allowing Preview E2E While Blocking Internal VPC
By default, `SandboxTemplate` (`networkPolicyManagement: Managed`) blocks all private RFC1918 networks. To allow Playwright/HTTP tests from an Agent Sandbox against **Ephemeral App Sandboxes** *without* exposing internal databases or control planes, configure `SandboxTemplate.spec.networkPolicy`:

```yaml
networkPolicyManagement: Managed
networkPolicy:
  ingress: [] # Default-deny all inbound connections to Agent Sandboxes
  egress:
    # 1. Allow DNS resolution
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    # 2. Allow HTTPS ONLY to the Ephemeral Preview Ingress Gateway (for Playwright/API tests)
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: preview-ingress-system
          podSelector:
            matchLabels:
              app.kubernetes.io/name: preview-envoy-gateway
      ports:
        - protocol: TCP
          port: 443
    # 3. Allow public internet (GitHub, PyPI, npm) while blocking RFC1918 & GCP Metadata IP
    - to:
        - ipBlock:
            cidr: 0.0.0.0/0
            except:
              - 10.0.0.0/8
              - 172.16.0.0/12
              - 192.168.0.0/16
              - 169.254.169.254/32
```

### 5.3 Tenant & Thread Privacy
- **Interactive CLI usage:** Enforced via OIDC JWT + `sandbox.mcp/owner-hash` label guard (see [docs/team-multi-tenancy.md](team-multi-tenancy.md)).
- **Slack / PR bot usage:** Every `SandboxClaim` is bound 1-to-1 to a `(source_type, channel_or_repo, thread_id)` key and requester user ID. Private Slack channel invocations restrict status/logs strictly to that channel; sensitive repos can maintain an explicit repo allowlist in the Orchestrator config.

### 5.4 Authentication & Authorization Without Tailscale (OAuth 2.1 PKCE + M2M `On-Behalf-Of`)
When operating over standard HTTPS Ingress without Tailscale/VPN:
1. **Human Engineers (Laptops) → Native MCP OAuth 2.1 + PKCE:**
   - Engineers register `https://sandbox-mcp.example.com/mcp` once; the gateway returns `401` with `/.well-known/oauth-protected-resource` pointing to Google Workspace / Okta / Keycloak.
   - `agy` / Claude Code completes browser SSO once, caches the refresh token in the OS keyring, and silently auto-refreshes `Authorization: Bearer <JWT>` (validated via IdP JWKS on every request).
2. **Slack DM / Channel Bots (In-Cluster) → M2M Projected ServiceAccount JWT + `X-On-Behalf-Of`:**
   - Because Slack DMs originate from a headless server pod (not the engineer's laptop), the Slack Bot Orchestrator authenticates itself via **M2M** using a 1-hour auto-rotated **Kubernetes Projected ServiceAccount Token** (verified by the gateway via `TokenReview` API).
   - After verifying Slack's `X-Slack-Signature` and mapping the Slack user ID to `alice@example.com`, the bot passes `X-On-Behalf-Of: alice@example.com`.
   - **Anti-Spoofing Rule:** The gateway **rejects/ignores** `X-On-Behalf-Of` on human OAuth tokens—only the verified `slack-orchestrator` M2M ServiceAccount may delegate user identity.
   - **Privacy & Phone-to-Laptop Handoff:** Each Slack DM claim is stamped `sandbox.mcp/owner-id = sha256(email)[:32]`, isolating teammates' DMs from each other while allowing an engineer who started a task via Slack DM on their phone to attach to that exact same sandbox from their laptop CLI later.
3. **Object-Level Authorization:** Every `sandbox_list`, `sandbox_exec`, `sandbox_read_file`, `sandbox_write_file`, and `sandbox_delete` enforces `claim.owner_id == caller.owner_id` (returning constant `Not Found` on mismatch to prevent enumeration) plus per-user concurrent claim quotas (`max 3` for `member`, unlimited for `admin`).

---

## 6. Stateful Workspace Lifecycle (`Warm` → `Running` → `Suspended` → `GC`)

`kubernetes-sigs/agent-sandbox` `v1beta1` natively supports attaching `volumeClaimTemplates` inside `SandboxTemplate` and toggling `Sandbox.spec.operatingMode` between `"Running"` and `"Suspended"`:

```mermaid
stateDiagram-v2
    [*] --> WarmSpare: SandboxWarmPool provisions\nPod + empty /workspace PVC
    WarmSpare --> ClaimedRunning: Slack @agent or CLI creates SandboxClaim\n(<1s adoption; WarmPool replenishes spare)
    ClaimedRunning --> Suspended: Turn complete & idle > 10 min\n(Pod terminated -> $0 CPU/RAM; /workspace PVC kept!)
    Suspended --> ClaimedRunning: Reply in same Slack thread / PR\n(Pod recreated & mounts existing PVC in ~2s)
    ClaimedRunning --> Deleted: PR merged / closed or TTL > 48h
    Suspended --> Deleted: PR merged / closed or TTL > 48h
    Deleted --> [*]: K8s OwnerReference GC deletes\nSandbox + Pod + /workspace PVC
```

**Why this matters economically:** An engineer can have 5 open PR threads across a whole day; while waiting for human code review, those 5 workspaces sit in `Suspended` state consuming **zero CPU and zero RAM** (only pennies of standard disk for `/workspace`), then resume with full `node_modules` / `.venv` / `git` state in ~2 seconds when a review comment lands!

---

## 7. Orchestrator Tool Surface Given to the Model

Keep the LLM's toolset small, composable, and split cleanly between **untrusted in-pod execution** and **trusted host-broker actions**:

| Category | Tool Name | Executes Where? | Purpose |
|---|---|---|---|
| **Code & Shell (`k8s-agent-sandbox-mcp`)** | `sandbox_exec` | Inside Agent Sandbox (`gVisor`) | Run git, linters, unit tests, compilers, curl, Playwright CLI |
| **Filesystem (`k8s-agent-sandbox-mcp`)** | `sandbox_read_file` | Inside Agent Sandbox (`gVisor`) | Read source files or base64 test artifacts/screenshots |
| **Filesystem (`k8s-agent-sandbox-mcp`)** | `sandbox_write_file` | Inside Agent Sandbox (`gVisor`) | Write/patch code or test scripts |
| **Filesystem (`k8s-agent-sandbox-mcp`)** | `sandbox_list_files` | Inside Agent Sandbox (`gVisor`) | Inspect repository tree |
| **Git / SCM Broker** | `repo_checkout_branch` | Orchestrator + Sandbox | Mints scoped 1h token, clones repo into `/workspace`, checks out feature branch |
| **Git / SCM Broker** | `github_upsert_pr` | Trusted Orchestrator | Pushes branch (via branch-name guard) and creates/updates Draft PR with screenshots |
| **Ephemeral Preview Broker** | `preview_deploy` | Trusted Orchestrator | Triggers deployment of `(repo, branch, commit_sha)` to your Ephemeral App Sandbox and returns `preview_url` |
| **Ephemeral Preview Broker** | `preview_logs` | Trusted Orchestrator | Fetches recent app/container logs from the target Ephemeral App Sandbox to debug 500s |
| **Collaboration** | `post_thread_update` | Trusted Orchestrator | Posts concise progress updates or clarifying questions back to the Slack thread / PR |

### Model Routing Strategy (Chief + Worker Pattern in Production)
Apply the exact same cost-tiering pattern used to build this repo:
- **Planner / Reviewer Turn (Claude Sonnet/Opus or Gemini Pro/Carbon):** Reads issue + stacktrace, formulates plan, and reviews final `git diff` before opening the PR.
- **Execution Loop Turns (Fast/Cheap Tier — Gemini Flash/Neon/Hydrogen or Haiku/Sonnet):** Runs iterative edit → `pytest` → lint → Playwright fix loops at 5–10× lower token cost.

---

## 8. Golden Agent Sandbox Image Specification

Build one shared internal base image (`<region>-docker.pkg.dev/<project>/agent-sandbox/devbox:latest`) pre-cached on GKE nodes via **GKE Image Streaming**:

```dockerfile
FROM mcr.microsoft.com/playwright/python:v1.51.0-noble
# Includes Ubuntu 24.04, Python 3.12, Node.js, headless Chromium/Firefox/WebKit

RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl jq ripgrep fd-find build-essential ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install fast Python & JS package managers
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/
RUN corepack enable && corepack prepare pnpm@latest --activate

# Non-root user matching GKE gvisor-patch.yaml (uid/gid 1000)
RUN usermod -l sandbox -d /home/sandbox -m ubuntu && groupmod -n sandbox ubuntu \
    && mkdir -p /workspace && chown -R 1000:1000 /workspace /home/sandbox

USER 1000:1000
WORKDIR /workspace
CMD ["sleep", "infinity"]
```

---

## 9. Phased Implementation Roadmap

### Milestone 1 — Core Sandbox Engine & MCP Transport *(Completed)*
- [x] `kubernetes-sigs/agent-sandbox` `v1beta1` controller + `SandboxTemplate` + `SandboxWarmPool`.
- [x] `k8s-agent-sandbox-mcp` Host/Orchestrator server over K8s Exec API + binary-safe tar streaming.
- [x] Kustomize overlays for local `kind` (`runc`) and GKE Agent Sandbox (`runtimeClassName: gvisor`).

### Milestone 2 — Suspend/Resume (`PVC`) & Golden Devbox Image *(~3–4 days)*
- [ ] Add `volumeClaimTemplates` (`workspace`, 10Gi) to `manifests/overlays/gke` so `/workspace` persists across pod restarts.
- [ ] Add `sandbox_suspend` and `sandbox_resume` tools to `k8s-agent-sandbox-mcp` (patching `Sandbox.spec.operatingMode`).
- [ ] Build & push the Golden Devbox image (git + `uv` + `pnpm` + Playwright) to Artifact Registry with GKE Image Streaming enabled.

### Milestone 3 — Slack `@agent` + GitHub App MVP *(~1 week)*
- [ ] Create internal GitHub App (scoped to selected repos) + Slack App (`app_mention` & thread `message` events).
- [ ] Build lightweight Python `agent-orchestrator` service in GKE connecting Slack threads ↔ LLM tool loop ↔ `k8s-agent-sandbox-mcp` ↔ Draft PR creation.
- [ ] Add idle reaper job (suspends sandboxes after 10m idle; deletes claims when PR closes or >48h).

### Milestone 4 — Ephemeral App Sandbox Bridge + Visual QA *(~1 week)*
- [ ] Implement `preview_deploy` and `preview_logs` broker tools wrapping your existing ephemeral preview deployment pipeline.
- [ ] Add `NetworkPolicy` egress rule allowing sandbox pods to reach `*.preview.internal:443`.
- [ ] Enable automatic Playwright E2E check + screenshot attachment on agent-authored PRs.

---

## 10. Estimated Monthly Run-Rate (15–30 Engineers)

| Component | Sizing | Est. Monthly Cost (GCP) |
|---|---|---|
| **GKE `gVisor` Spot Node Pool** (`e2-standard-8`, 1–3 nodes autoscaled, scaled down off-hours) | 5 warm pods + burst up to 15 concurrent active sandboxes | **$45 – $85 / mo** |
| **Persistent Disks (`standard-rwo` PVCs)** | ~20 suspended thread workspaces × 10 GB (auto-GC'd after 48h) | **$8 – $12 / mo** |
| **Orchestrator Pod + Redis/Postgres State** | Runs on existing GKE cluster | **~$0 incremental** |
| **LLM API Tokens** | Tiered Planner + Worker routing (~20–40 tasks/day) | **Pay-per-use** *(0 seat tax)* |
| **Total Platform Overhead** | Replaces 15–30 × $500/mo SaaS agent seats ($7,500–$15,000/mo) | **~$60 – $100 / mo + tokens** |
