---
title: "Zero-trust AI agents: SPIFFE agent identity, CMEK and internal PKI"
description: "Least-privilege service accounts, SPIFFE agent identity grants, CMEK keys, Secret Manager and an internal root CA for a zero-trust agent platform on Google Cloud."
---

# 3.3 Cryptographic Trust — SPIFFE Agent Identity, CMEK & Internal PKI (Layer 3)

## 1. Proving Who Is Calling Whom—Without Shared Secrets

Follow a single question from a support agent assisting **Camila Rocha** with order `ORD-2026-4102`: *"What is the status of order ORD-2026-4102, and is it still eligible for a refund?"*

In a naive agent deployment, `support-assistant` and `order-ops-specialist` run under a shared Google Cloud service account (or worse, hold static API keys in environment variables), and talk to internal tools over plain HTTP or `verify=False` TLS. That creates three unacceptable enterprise risks:
1. **The Confused-Deputy Problem:** If every agent shares a single identity or an organization-wide wildcard grant, nothing stops a general-purpose consumer chatbot from bypassing the order operations specialist and querying `customers` or `orders` directly—or impersonating a human user.
2. **Uncontrolled Key & Secret Sprawl:** When developers create KMS keys or database secrets inside their own application projects, a compromised workload can modify its own security controls or read secrets it has no business touching.
3. **Unverifiable Internal TLS:** Because `.internal` domain names (`*.esmeralda.internal`) do not exist on the public internet, Let's Encrypt and public Certificate Authorities cannot issue certificates for them. Teams often disable TLS verification (`verify=False`), blinding the network to man-in-the-middle attacks.

**Layer 3 establishes cryptographic trust across all three fronts before any agent or gateway starts:**
* **Three-Identity Delegation & GEAP SPIFFE Agent Identity:** Every Reasoning Engine receives its own Google-attested SPIFFE identity (`spiffe://` / `principal://...`), backed by auto-rotated 24-hour X.509 certificates. Across every request, Esmeralda cleanly separates **User Identity** (the human end user's OAuth 2.0 token), **Agent Identity** (the specific engine's cryptographic SPIFFE ID), and **Delegated Identity** (3LO/2LO credentials brokered via Agent Identity Auth Manager). At the Central Agent Gateway, per-target `roles/iap.egressor` policies on the Agent Registry entries decide which agent identities may call each agent and MCP server: the specialist's entry lists the CX orchestrator, and the MCP server entries list the specialist. The agent projects reach the system Google API endpoints through a policy on each of those entries; nothing is granted on the registry itself (see [section 4](#4-three-identity-delegation-per-target-spiffe-governance) for what this does and doesn't cover yet).
* **Centralized CMEK & Secrets in `governance`:** Cloud KMS Customer-Managed Encryption Keys (90-day rotation) and platform secrets live exclusively inside `esm-<env>-governance-<sfx>` under SecOps control.
* **Internal Root CA & Entry Point Leaf Certificate (`*.esmeralda.internal`):** Layer 3 mints a 10-year private Root CA and signs the 1-year leaf certificate for `*.esmeralda.internal`. Every TLS handshake—from the agent container (`esmeralda run`) through the Central Agent Gateway to the internal HTTPS load balancer—is cryptographically verified end-to-end.

* **Module:** [`infrastructure/modules/3-security/`](../../../infrastructure/modules/3-security/main.tf) (`main.tf`, [`agent_identity.tf`](../../../infrastructure/modules/3-security/agent_identity.tf), [`pki.tf`](../../../infrastructure/modules/3-security/pki.tf))
* **Live config:** `infrastructure/live/<env>/layer-3-security/`
* **Deploy:** `uv run esmeralda deploy --layer 3 --env <env>` (or `make deploy-security ENV=<env>`)

> [!NOTE]
> **Telemetry lives in Layer 4.** Log sinks, the BigQuery telemetry dataset, DLP, alerts, dashboards, FinOps views and Model Armor templates are created by the governance layer (`modules/4-governance`). See [Centralized Monitoring & FinOps](../3-agentops-and-lifecycle/03-centralized-monitoring-and-dashboards.md) and the [Central Agent Gateway](../3-agentops-and-lifecycle/01-central-agent-gateway.md).

---

## 2. Why We Built It This Way (Key Decisions & Rationale)

| Decision | Alternative Considered | Why We Chose This |
| :--- | :--- | :--- |
| **Native GEAP SPIFFE Agent Identity (`principal://...`) + Three-Identity Delegation** | Shared service accounts, static JSON keys, or service-account impersonation chains | Gives every Reasoning Engine a unique, hardware-backed X.509/SPIFFE identity (`spiffe_id` / `agent_identity_principal`) with zero rotatable keys, while preserving end-user attribution via `User-Auth-Token` and Auth Manager 3LO delegation. |
| **Per-Target IAP Egress Policies (`roles/iap.egressor` per Agent Registry entry), none on the registry itself** | Org-wide wildcard (`system.id.goog/*`), a registry-wide grant (conditioned or not), or flat project-level invoker grants | Narrows the **Confused-Deputy bypass** at the gateway: only the identities listed on the `order-ops-specialist` entry (the CX orchestrator) and on the `notifications`, `orders` and `notifications` entries (the specialist) pass IAP for those targets. A grant on the registry itself is inherited by every entry, so the agent projects' access to the system Google API endpoints is a policy on each of those entries, and new entries (external targets included) start closed. |
| **Centralized KMS Key Ring & Secrets in `esm-<env>-governance-<sfx>`** | Per-project KMS keys created by application teams | Enforces strict Separation of Duties (SoD): SecOps owns key rotation (90 days) and secret access logs in one project, while workload identities receive only `cryptoKeyEncrypterDecrypter` or `secretAccessor`. |
| **Terraform-Managed Internal Root CA (`*.esmeralda.internal`)** | Disabling TLS verification (`verify=False`) or baking certs into Docker images | Public CAs cannot sign `.internal` domains. Generating the Root CA and entry point leaf in Layer 3—and injecting the public CA bundle at deploy time via `AGENT_GATEWAY_ROOT_CERTIFICATES`—gives full TLS verification while keeping container images environment-agnostic. |

---

## 3. Persona & Role Breakdown: Who Owns Security & IAM?

| Engineering Persona | Role & Daily Responsibilities | What They Own | What They NEVER Touch |
| :--- | :--- | :--- | :--- |
| **SecOps / Security Lead** | Managing CMEK key rotation policies (90 days), Secret Manager access policies, and the internal Root CA. | `infrastructure/modules/3-security/`, KMS key ring, secrets, Root CA. | Application prompt graphs, tool Python code. |
| **Platform / Identity Engineer** | Provisioning workload Service Accounts, Agent Identity grants and cross-project IAM bindings. | Service Account definitions (`sa-order-ops-spec-<env>`, `sa-support-assistant-<env>`, `sa-esmeralda-mcps-<env>`, ...). | Direct database SQL schemas or prompt tuning. |
| **AI Application Developer** (CX or AI CoE team) | Consuming IAM-authenticated identities to call private APIs without hardcoded tokens. | Minting Google ID and access tokens as the agent's own Agent Identity (`esmeralda.auth`) programmatically. | KMS key policies, root passwords, or IAM role definitions. |

---

## 4. Three-Identity Delegation & Per-Target SPIFFE Governance

* **What GEAP Agent Identity is:** a Google-issued, cryptographically attested [SPIFFE](https://spiffe.io/) identity given to each Agent Runtime (Vertex AI Reasoning Engine) deployed with `identity_type = AGENT_IDENTITY`, backed by auto-rotated 24-hour X.509 certificates, mTLS, and DPoP token binding:
  * **Per-engine SPIFFE URI (`spiffe_id` output):**
    `spiffe://agents.global.org-<ORG_ID>.system.id.goog/resources/aiplatform/projects/<PROJECT_NUMBER>/locations/<REGION>/reasoningEngines/<ENGINE_ID>`
  * **Per-engine IAM Principal (`agent_identity_principal` output):**
    `principal://agents.global.org-<ORG_ID>.system.id.goog/resources/aiplatform/projects/<PROJECT_NUMBER>/locations/<REGION>/reasoningEngines/<ENGINE_ID>`
  * **Project-scoped PrincipalSet (never org-wide `system.id.goog/*`):**
    `principalSet://agents.global.org-<ORG_ID>.system.id.goog/attribute.platformContainer/aiplatform/projects/<PROJECT_NUMBER>`
  * **Organization of the trust domain:** for a project whose parent is the organization, `<ORG_ID>` comes from the project itself. For a project under a folder, it comes from `ESMERALDA_ORG_ID` (optional, in the [user-local env file](../4-esmeralda-library/guide.md#terragrunt-variables-user-local-env-file)) when set; otherwise Terraform looks up the folder's organization, which needs `resourcemanager.folders.get` on the folder chain (for example `roles/browser` on the top folder) for the identity running Terraform. Every layer that builds these principals passes the same `org_id`. Details and the error you get without either: [Central Agent Gateway, section 3.2](../3-agentops-and-lifecycle/01-central-agent-gateway.md#32-agent-identity-spiffe).
* **Three-Identity Delegation Architecture:** Following the Gemini Enterprise Agent Platform (GEAP) security model, Esmeralda separates and coordinates three distinct identity contexts across every request:
  1. **User Identity:** The initiating human end user's identity, authenticated via OAuth 2.0 / OIDC (`user_auth_token`).
  2. **Agent Identity (`spiffe://` / `principal://`):** Each Reasoning Engine's unique, cryptographically attested workload identity (`adk-agent` and `a2a-agent` export both `spiffe_id` and `agent_identity_principal`, and bind atomic GCS buckets—plus the fallback spoke BigQuery dataset when centralized telemetry `central_events_dataset_id` is unset—directly to `local.agent_identity_principal`; when Layer 4 centralized telemetry is enabled, agents skip creating unused spoke datasets and write directly to `esmeralda_telemetry_logs_<env>`). It is also the identity the agent calls out as: `SERVICE_ACCOUNT_EMAIL` is not set, so the agent mints its outbound tokens as its own Agent Identity, and each callee grants that agent's `principal://` (see [Outbound tokens and the Agent Gateway](#outbound-tokens-and-the-agent-gateway)). The deprecated `legacy_shared_invoker = true` fallback (in `env.yaml`, kept for one release; it replaces the removed `enable_native_spiffe_auth` variable) makes agents impersonate the shared `sa-mcp-invoker-<env>` again.
  3. **Delegated Identity:** Scoped 3-legged OAuth (3LO) or brokered tool credentials managed by Agent Identity Auth Manager (`agentidentitycredentials.googleapis.com`), attributing every downstream tool invocation to both the initiating end user and the calling agent's SPIFFE ID.
* **Delegated user credential rules:** the user's credential (Auth Manager 3LO token when configured, else the user's own token) is forwarded only to targets that opted in (`ESMERALDA_USER_CREDENTIAL_TARGETS`, generated from the catalog's `user_credential` block), in their configured header (default `X-User-Token`), and never enters baggage, spans, logs, usage records or persisted session state. See [Delegated user credential](../4-esmeralda-library/guide.md#delegated-user-credential).
* **Per-Target Agent Gateway IAP Policies (Narrowing the Confused-Deputy Bypass):**
  * Instead of granting an organization-wide wildcard (`principalSet://.../org-*/*`) or applying a single flat member list across every Agent Registry entry, [`grant_iap_egress.sh`](../../../infrastructure/modules/_shared/scripts/grant_iap_egress.sh) (run by Layer 4 and again by the Layer 5 [`iap-egress`](../../../infrastructure/modules/5-workloads/iap-egress/main.tf) unit) writes **per-target `roles/iap.egressor` policies** (`IAP_TARGET_POLICIES_JSON` / `var.target_iap_members`):
    * **On `--agent=order-ops-specialist`:** `support-assistant`'s attested `agent_identity_principal` (plus the test VM SA).
    * **On `--mcp-server={knowledge-base,orders,customers,refunds,notifications}`:** `order-ops-specialist`'s attested `agent_identity_principal` (plus the test VM SA). The CX orchestrator is not listed, so the gateway denies its calls to the MCP servers.
  * **Source of truth: the service catalog.** These member lists are not written by hand. Each target's `callers` in [`catalog/`](../3-agentops-and-lifecycle/06-service-catalog.md) compile into `iap_egress` in `catalog/.resolved/<env>.json` as `<unit>:<output>` references, and the `iap-egress` unit maps them to unit outputs (an unmapped reference fails the plan). The same `callers` grant Cloud Run `run.invoker` on MCP servers and `aiplatform.user` on agent projects, so the gateway lists and the callee's IAM can't drift apart; `make test-guards` checks that each compiled list names exactly the target's catalog callers. The orchestrator is a caller of the specialist only, so its Agent Identity is neither on the MCP gateway lists nor among the MCP services' `run.invoker` members. No shared identity is added to any list: agents call out as their own Agent Identity, so each list names exactly the calling agents' principals.
  * **Google APIs, declared in the catalog and granted entry by entry:** the agents also reach Google APIs through the gateway (Gemini, sessions, telemetry, BigQuery, ...). Only the APIs the catalog declares are registered ([`google_apis`](../3-agentops-and-lifecycle/06-service-catalog.md#google-apis)), and each agent reaches only the baseline (`telemetry`, `<region>-aiplatform`, `cloudresourcemanager`, `iamcredentials`) plus the APIs it declares itself: the orchestrator adds `aiplatform` (Gemini); the specialist adds `aiplatform`, `bigquery`, `bigquerystorage` and `storage` (its BigQuery analytics plugin). Layer 4 writes the agent projects' `principalSet`s on each baseline entry (so a replaced engine can start before its new identity is granted), and the `iap-egress` unit writes each per-agent entry with the declaring agents' `principal://` only. No Vertex AI / Agent Runtime service agent and no workload service account is on any list: with Agent Identity an engine egresses as itself. A grant on the Agent Registry itself would be inherited by every entry (agents, MCP servers and external targets included), and IAM allow policies only add, so a per-target policy couldn't take that access away. Earlier versions scoped a registry-wide binding with an IAM condition on the `.../iap_web/agentRegistry/endpoints/` prefix, but every endpoint-type entry matches it, external endpoints too. Layer 4 verifies its entries and then clears that registry-wide binding; the script refuses to write a registry-wide binding at all.

> [!WARNING]
> **Known gap (follow-up):** the per-target policies only cover calls that reach a target through its own registry entry. An agent that can use the Vertex AI (`aiplatform` or `<region>-aiplatform`) Google API entries can call an Agent Runtime engine's A2A API directly through them, which skips the agent entry. An agent holding `aiplatform.user` on a callee agent's project can therefore call any engine in that project. Callers are distinguishable on the callee side (each agent calls as its own principal), but restricting "only the orchestrator may call the specialist" end to end also needs per-engine `aiplatform` IAM on the callee.
* **Supporting Service Accounts:** Provision isolated service accounts per workload for MCP execution, ingress gateways, and fallback execution when `enable_agent_identity = false`:
  1. `sa-esmeralda-mcps-<env>`: Cloud Run MCP tool execution.
  2. `sa-mcp-invoker-<env>` (deprecated, kept for one release): shared invoker SA used only with `legacy_shared_invoker = true`. Agents then impersonate it to mint Google ID tokens for Cloud Run MCP calls (and access tokens for A2A calls to agent hosts served by the built-in `direct` backend). By default it holds no grants.
  3. `sa-order-ops-spec-<env>`: AI CoE specialist fallback runtime identity if Agent Identity is disabled.
  4. `sa-support-assistant-<env>`: CX orchestrator fallback runtime identity if Agent Identity is disabled.
  5. `sa-esmeralda-envoy-<env>`: Envoy adapter runtime (used when `envoy` is in `gateways.enabled`). The former Kong service account (`sa-esmeralda-kong-<env>`) is gone with Kong; the default `direct` backend has no runtime identity.
  6. `sa-esmeralda-test-vm-<env>`: Private test VM identity with scoped invoker permissions.

  The CI/CD identities `sa-esmeralda-builder` and `sa-esmeralda-promoter` are created in the shared Layer 0 project, not here. When `enable_agent_factory = true`, Layer 3 ([`factory_identities.tf`](../../../infrastructure/modules/3-security/factory_identities.tf)) also provisions one service account per (paying team × factory agent) declared in the catalog (`fa-<team code>-<agent code>-<env>`), each attributed to the team whose Scion project runs it; see **[6.1 Governed Agent Factory (Scion)](../5-integrations/scion-factory.md)**.

### Outbound tokens and the Agent Gateway

Agents call private `*.esmeralda.internal` hosts with tokens minted for their own Agent Identity (`esmeralda.auth`, see the [library reference](../4-esmeralda-library/reference.md)):

* **Agent Runtime hosts (A2A over `direct`):** an OAuth2 access token. Agent Runtime accepts the agent's access token, and the callee project grants the caller's principal `roles/aiplatform.user`.
* **Cloud Run MCP hosts:** a Google-signed ID token for the host's audience, which Cloud Run checks against the service's `roles/run.invoker` members (the caller's principal).

On Agent Runtime, google-auth (2.61 and later) mints **certificate-bound** ID tokens by default: they carry a `cnf.x5t#S256` claim tied to the workload's X.509 certificate. Cloud Run checks that binding against the TLS client certificate it sees, and the Agent Identity documentation states that a bound ID token only works over a direct mTLS connection to a `*.mtls.run.app` URL. Calls to MCP hosts cross the Agent Gateway and the internal load balancer, which both terminate TLS, so Cloud Run never sees the agent's certificate and rejects the token (`401 invalid_token`). The library therefore uses the documented per-call opt-out, `google.oauth2.id_token.fetch_id_token_credentials(audience, bind_id_token=False)`, for ID tokens only. Access tokens keep the library default (bound), so calls to Google APIs keep their binding protection. The container-wide switch `GOOGLE_API_ENABLE_RUNTIME_BOUND_TOKEN=false` is not used: it would unbind access tokens too.

> [!NOTE]
> **Trade-off:** an unbound Agent Identity ID token is a bearer token, and it lives longer than a service-account ID token minted through IAM (observed: 12 hours, against 1 hour). The blueprint accepts this because these tokens only travel to private `*.esmeralda.internal` hosts behind the Agent Gateway, Cloud Run ingress is internal and load balancing only (`INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`), and the gateway's IAP egress check authorizes the caller's mTLS Agent Identity on every hop an agent makes.
>
> **Product gap:** certificate-bound ID tokens don't survive TLS-terminating intermediaries such as the Agent Gateway and load balancers. Closing it needs one of: the gateway forwarding a verifiable assertion of the caller, Cloud Run honouring a binding the gateway has already verified, or short-lived unbound ID tokens for gateway paths.

#### Moving an existing environment off the shared invoker (zero downtime)

`legacy_shared_invoker = true` is purely additive: the agents keep impersonating `sa-mcp-invoker-<env>`, the shared account keeps its grants (and the MCP caller guard accepts it), and every callee *also* grants the agents' own principals. That gives a two-phase switch with no window where a call is refused:

1. **Phase A, `legacy_shared_invoker = true`:** build the agent images with this library version, then apply Layer 3, the MCP service units, the agent units and `iap-egress`. Nothing is removed; the agent principals gain `run.invoker` on the MCP services and `aiplatform.user` on the callee agent projects. Run `esmeralda verify`.
2. **Phase B, `legacy_shared_invoker = false`:** apply the agent units first (they stop setting `SERVICE_ACCOUNT_EMAIL` and call out as their own Agent Identity, which every callee already accepts) and run `esmeralda verify`. Then apply the MCP service units, `iap-egress` and Layer 3, which remove the shared account from the invoker lists and the caller guard and drop its grants. Run `esmeralda verify` again.

Rolling back is the same switch in reverse: set `legacy_shared_invoker = true` and apply Layer 3 and the service units before the agent units.

---

## 5. Security, IAM & PKI Topology

```mermaid
flowchart TD
    subgraph Gov["esm-env-governance-sfx (SecOps Control Plane)"]
        KMS["Cloud KMS keyring-esmeralda-env<br/>• key-esmeralda-secrets-env (90d rotation)"]
    end

    subgraph GW["esm-env-gateway-sfx"]
        CA["Secret esmeralda-internal-root-ca-env<br/>(public Root CA cert only)"]
        Leaf["Regional SSL cert cert-esmeralda-ilb-*<br/>(entry point leaf)"]
    end

    subgraph Workloads["Workload Service Projects"]
        P_MCPS["esm-env-mcps-sfx<br/>MCP services (run.invoker per caller principal)"]
        P_AICOE["esm-env-ai-coe-agents-sfx (AI CoE)<br/>Agent Identity principalSet<br/>SA: sa-order-ops-spec-env"]
        P_CX["esm-env-cx-agents-sfx (CX)<br/>Agent Identity principalSet<br/>SA: sa-support-assistant-env"]
    end

    P_CX -.->|"calls as own Agent Identity (aiplatform.user)"| P_AICOE
    P_AICOE -.->|"calls as own Agent Identity (run.invoker)"| P_MCPS
    CA -.->|"Signs entry point *.esmeralda.internal leaf (in Layer 3)<br/>Trusted by Agent Gateway (Layer 4)"| Leaf
```

---

## 6. Technical Architecture & In Practice (`modules/3-security/`)

### 1. Cloud KMS CMEK Keys (`google_kms_crypto_key`)
**What it is:** a Customer-Managed Encryption Key (CMEK) is a Cloud KMS key you own and control that a Google service uses to encrypt your data at rest; disabling it makes the data unreadable.

**In Esmeralda** (key ring `keyring-esmeralda-<env>` in the governance project):
* **Secrets Key (`key-esmeralda-secrets-<env>`)**: 90-day automatic rotation (`7776000s`). Grants `roles/cloudkms.cryptoKeyEncrypterDecrypter` to the governance Secret Manager service agent for CMEK-encrypted secrets.
* **Brownfield:** with `byo_security = true`, the key ring and key are skipped and `existing_secrets_key_id` is used instead.

---

### 2. Workload Service Accounts & Permissions

| Service Account | Hosted Project | Granted IAM Roles | Purpose |
| :--- | :--- | :--- | :--- |
| **`sa-<service>-<env>`** | `esm-<env>-mcps-<sfx>` | `logging.logWriter`, `monitoring.metricWriter`, `cloudtrace.agent`, `telemetry.writer`; `compute.networkUser` on the core subnet | Per-service Cloud Run MCP server execution & telemetry. |
| **`sa-mcp-invoker-<env>`** (deprecated) | `esm-<env>-mcps-<sfx>` | None by default. Only with `legacy_shared_invoker = true`: `run.invoker` on the MCPs project, and both agent `principalSet`s hold `iam.serviceAccountTokenCreator` on this account only (never project-wide, see the note below the table) | One-release fallback identity agents impersonate to call MCP tools and agents. |
| **`sa-order-ops-spec-<env>`** | `esm-<env>-ai-coe-agents-<sfx>` | `logging.logWriter` (plus fallback runtime roles when `enable_agent_identity = false`); `compute.networkUser` on the core subnet | AI CoE specialist fallback runtime identity. |
| **`sa-support-assistant-<env>`** | `esm-<env>-cx-agents-<sfx>` | `aiplatform.user`, `storage.objectAdmin`, `telemetry.writer`, logging/monitoring/trace writers; `compute.networkUser` on the core subnet; `iam.serviceAccountTokenCreator` on the specialist SA | CX orchestrator (fallback runtime identity). |
| **`sa-esmeralda-envoy-<env>`** | `esm-<env>-gateway-<sfx>` | `aiplatform.user`, `run.invoker`, logging/monitoring/trace writers; when `envoy` is enabled, Layer 5 adds it as invoker of the MCP services and the specialist, and grants it `aiplatform.user` in the CX agents project. Envoy forwards with this identity, so only the catalog callers of the hosts routed to Envoy may invoke it | Envoy on Cloud Run. |
| **`sa-esmeralda-test-vm-<env>`** | `esm-<env>-cx-agents-<sfx>` | `run.invoker` (on the MCPs & AI CoE projects), `aiplatform.user`, logging/monitoring/trace writers, `iam.serviceAccountTokenCreator` (on self) | Private test VM debugging & testing. |

> **No project-wide token minting for agents.** Agent identities never hold `roles/iam.serviceAccountTokenCreator` (or another role that can mint tokens) at project, folder or organization level. Such a grant would let an agent impersonate every service account of its project. In the CX agents project that includes `sa-esmeralda-test-vm-<env>`, which can invoke the MCP services, so the orchestrator could bypass the catalog. Agents call out as their own Agent Identity, so by default they hold no token-minting role at all (with `legacy_shared_invoker = true`, only on the shared invoker account). `tests/security/test_agent_impersonation_scope.py` enforces this, together with "no project-level `run.invoker` on the MCPs project for agent identities", "`SERVICE_ACCOUNT_EMAIL` only behind the legacy flag", "no shared identity in the compiled catalog", "MCP invokers are agent principals" and the Envoy invoker rule.

Invoke rights on individual MCP services and agents also come from the `callers` list of each [service catalog](../2-workloads-and-catalog/01-ingress-gateways.md#1-the-service-catalog) entry, granted in Layer 5. An agent caller is granted as its Agent Identity principal (`<unit>:agent_identity_principal`, resolved to `principal://…/reasoningEngines/<ENGINE_ID>`): `roles/run.invoker` on an MCP service (the service units depend on the agent units for that output), and `roles/aiplatform.user` on the callee agent's project for A2A over `direct` (granted by the `iap-egress` unit, which runs after every agent, so agents never depend on each other). Service-account callers (test VM, Apigee proxy) and enabled adapters are granted as their service accounts.

---

### 3. Agent Identity Grants ([`agent_identity.tf`](../../../infrastructure/modules/3-security/agent_identity.tf)) & Per-Target IAP Egress ([`grant_iap_egress.sh`](../../../infrastructure/modules/_shared/scripts/grant_iap_egress.sh))

| Identity (`principal://` / `principalSet://`) | Roles in its own project & atomic resources | Project-level `roles/iap.egressor` & `roles/run.invoker` | Agent Registry IAP Egress (`iap-egress`) |
| :--- | :--- | :--- | :--- |
| **CX orchestrator** (`support-assistant`) | `aiplatform.user`, `storage.objectAdmin`, `bigquery.dataEditor`, `bigquery.jobUser`, `telemetry.writer`, logging/monitoring/trace writers; direct `principal://` bindings on its atomic GCS buckets (and fallback BigQuery dataset only when centralized telemetry is unset) | `roles/iap.egressor` **only** on `ai-coe-agents` (never on `mcps`) | Listed on `--agent=order-ops-specialist`; system Google API endpoints through their per-entry policies; not listed on any MCP server entry |
| **AI CoE specialist** (`order-ops-specialist`) | the above plus `dlp.user`; direct `principal://` bindings on its atomic GCS buckets (and fallback BigQuery dataset only when centralized telemetry is unset) | `roles/iap.egressor` (no project-level `run.invoker` on `mcps`: MCP invoke rights come per service from the catalog callers) | Listed on `--mcp-server=notifications`, `--mcp-server=orders`, `--mcp-server=customers` (and, in dev, `--endpoint` of the synthetic `external-probe`); system Google API endpoints through their per-entry policies |

This separates the two agents at the GCP project layer and at the Central Agent Gateway: the gateway lets the **CX** orchestrator through to the **AI CoE** specialist's entry only, and the **AI CoE** specialist through to the MCP tool server entries. The gap described in the [warning above](#4-three-identity-delegation-per-target-spiffe-governance) (A2A calls through the generic Vertex AI endpoint, no per-engine `aiplatform` IAM yet) still applies.

---

### 4. Platform Service-Agent Grants
* **Artifact Registry reader:** the Vertex AI, Reasoning Engine and Cloud Run service agents of the agent, MCPs and gateway projects get `roles/artifactregistry.reader` on **this environment's repository only** in the shared CI/CD project (dev → `esmeralda-containers`, prd → `esmeralda-containers-release`), so BYOC images can be pulled.
* **Agent Gateway binding:** the Vertex AI service agents of both agent projects get `roles/networkservices.viewer` on the governance project, so their engines can bind to the central Agent Gateway.
* **Network:** the same service agents get `roles/compute.networkUser` on the net-host project.

---

### 5. Internal Root CA ([`pki.tf`](../../../infrastructure/modules/3-security/pki.tf))
**What it is:** a self-signed root certificate authority that only clients which explicitly install it will trust. Esmeralda needs one because no public CA issues certificates for the private `esmeralda.internal` zone.

**In Esmeralda:**
* `tls_private_key.internal_ca` + `tls_self_signed_cert.internal_ca` ("Esmeralda Internal Root CA", RSA 2048, 10 years), generated by the Terraform `tls` provider.
* The **public** certificate (never the key) is stored in Secret Manager as `esmeralda-internal-root-ca-<env>` in the gateway project, for operators and test clients.
* Layer 3 also signs the **entry point leaf** itself (`tls_locally_signed_cert.entrypoint`, SANs `esmeralda.internal` and `*.esmeralda.internal` only, 1 year) and stores it with the CA chain as the regional SSL certificate `cert-esmeralda-ilb-*` in the gateway project (output `entrypoint_ssl_certificate_id`), which the Layer 5 entry point HTTPS proxy presents. The CA private key never leaves Layer 3: it is not exposed as an output.
* Layer 4 puts the Root CA into the Agent Gateway TrustConfig and the agent trust bundle. Nothing is baked into images: certificates reach the agents at deploy time via `AGENT_GATEWAY_ROOT_CERTIFICATES`. Full walkthrough: [TLS and certificates](../3-agentops-and-lifecycle/01-central-agent-gateway.md#5-tls-and-certificates-why-we-need-self-signed-cas) and [BYOC](../3-agentops-and-lifecycle/01-central-agent-gateway.md#6-bring-your-own-container-byoc).

> [!CAUTION]
> The Root CA private key is stored in Terraform state. Treat the state backend as secret material.

---

## 7. Verification & Runbook

### Inspect Layer 3 Security Outputs via the `esmeralda` CLI
```bash
# Inspect Layer 3 outputs (service account emails, KMS key IDs, SSL certificate ID)
uv run esmeralda status --env dev --unit layer-3-security

# Plan Layer 3 changes (read-only)
uv run esmeralda plan layer-3-security --env dev
```

### Verify Secret Manager KMS Access
```bash
# Verify the Secret Manager service agent has Encrypter/Decrypter on the secrets CMEK key
gcloud kms keys get-iam-policy key-esmeralda-secrets-dev \
    --keyring=keyring-esmeralda-dev \
    --location=us-central1 \
    --project="$(uv run esmeralda status --env dev --unit layer-1-projects --output governance_project_id)"
```

### Read the Internal Root CA Certificate
```bash
gcloud secrets versions access latest --secret=esmeralda-internal-root-ca-dev \
    --project="$(uv run esmeralda status --env dev --unit layer-1-projects --output gateway_project_id)" \
  | openssl x509 -noout -subject -enddate
```
