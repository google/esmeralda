---
title: "AI agent FinOps: per-team LLM token chargeback in BigQuery"
description: "Attribute every Gemini token to the calling team with OpenTelemetry baggage, central log sinks, BigQuery chargeback views, SLOs and Cloud Monitoring dashboards."
---

# 2.3 FinOps, Telemetry & Cross-Team Chargeback

Imagine it is the first Monday of the month. The store's **Chief Financial Officer (CFO)** and **VP of Engineering** sit down to review the cloud bill for the new AI customer support platform.

In a naive multi-agent deployment, that meeting turns into an argument within five minutes:
* The **AI Center of Excellence (AI CoE)** owns the project `esm-<env>-ai-coe-agents-<sfx>`, where `order-ops-specialist` runs. Because the specialist performs the heavy order-operations reasoning and calls four MCP tools (`orders`, `customers`, `refunds`, `notifications`), most of the Gemini token spend appears on the AI CoE project's GCP invoice.
* Yet the AI CoE team didn't initiate a single one of those requests! Every order support call was triggered on behalf of **Camila Rocha** and thousands of other customers talking to `support-assistant`, owned by the **Customer Experience (CX) team** in `esm-<env>-cx-agents-<sfx>`.
* Worse, when a request slows down or a prompt loop spikes token consumption at 3:00 AM, SREs shouldn't have to SSH into five separate GCP projects—or grant application developers broad access to production database logs—just to reconstruct a single conversation.

How do we give FinOps **per-request, team-attributed token chargeback across project boundaries**, give Engineering **near-real-time Golden Signals and runaway-loop alerts**, and give SecOps **centralized audit log views and an archival bucket configured for long-term retention**—all while preserving strict project isolation?

Esmeralda solves this in **Layer 4 (`infrastructure/modules/4-governance`)** with a **Hub-and-Spoke Telemetry & FinOps Architecture** centered in `esm-<env>-governance-<sfx>`, paired with **OpenTelemetry caller baggage propagation** (`caller.project_id` and `caller.agent_name`) built into the [`esmeralda` runtime library](../4-esmeralda-library/index.md).

---

## Tracing Camila Rocha's Order Support Query Across Two Teams' Budgets

When Camila Rocha asks `support-assistant` to check her order status, here is how Esmeralda tracks both the technical latency and the financial cost across project boundaries:

1. **Caller Context & Distributed Trace Propagation (`caller.project_id`, `caller.agent_name`, `traceparent`):**
   When `support-assistant` (in `esm-<env>-cx-agents-<sfx>`) calls `order-ops-specialist` (in `esm-<env>-ai-coe-agents-<sfx>`) over A2A, `esmeralda.a2a` sends `caller_context` and the active W3C `traceparent`/`tracestate` in A2A request metadata (and `traceparent` on the HTTP request). Inside the specialist container, `esmeralda serve --otel-to-cloud` enables Cloud Trace, Cloud Logging, and Cloud Monitoring exporters plus GenAI SDK, httpx, and gRPC instrumentation, propagates incoming trace context from `Google-Agent-Engine-Traceparent` (attaching `supportID` via `TopSpanProcessor`), and force-flushes traces and logs per request. `EsmeraldaTelemetryPlugin` attaches `caller.project_id` and `caller.agent_name` to OpenTelemetry baggage (and adds a span link back to the caller's A2A span whenever Agent Runtime re-roots the trace across the hop), `BaggageSpanProcessor` ([`telemetry.py`](../../../packages/esmeralda/src/esmeralda/telemetry.py)) copies those caller attributes onto every child Cloud Trace span (including the specialist's Gemini model calls and ADK tool calls), and `esmeralda.mcp.headers_for()` injects `traceparent`/`tracestate` onto each outbound MCP request so the MCP services continue the specialist's trace.
2. **One usage record per model call, tool call and gateway request (`esmeralda.usage`):**
   Every producer writes the same structured JSON record: the agents (any framework, through the `esmeralda` library), and any gateway that adopts the contract (`source = gateway`; the Apigee partner proxies and the Apigee LLM gateway do). Each record carries `"schema": "esmeralda.usage"`, a `schema_version`, the `event` (`llm.call`, `tool.call`, `agent.invocation`, `gateway.request`), `source` (`gateway` or `workload`), the serving `workload`, the `caller` (`principal`, `team`, `verified`), OpenTelemetry GenAI token counts (`gen_ai."usage.input_tokens"`, ...), tool details and the W3C `trace_id`. The contract lives in `contracts/usage-event.schema.json`.
3. **A sink keyed on the record type, not on a log name:**
   A Layer 4 sink in every project routes `jsonPayload.schema = "esmeralda.usage"` into a dedicated BigQuery dataset (`esmeralda_usage_<env>`), wherever the record was logged (Agent Engine stdout, Cloud Run, Apigee, the Cloud Logging API).
4. **Gateway and workload records joined, billed to the verified team (`vw_monthly_agent_chargeback` & `vw_request_level_telemetry`):**
   In BigQuery, the views join the gateway and workload records of one request on `trace_id`, prefer the gateway's tokens and caller identity, calculate the USD cost of Camila's request, quantify how much Gemini context caching saved (`cache_hit_ratio_pct`), and roll up monthly chargeback by **verified team**, agent and model.

---

## Why We Built It This Way: Architectural Decisions

| Architectural Choice | Alternative Considered | Why Esmeralda Chose This Design |
| :--- | :--- | :--- |
| **Hub-and-Spoke Log Sinks into a Central Governance BigQuery Dataset** | Querying logs separately inside each team's project, or running a single shared project for all teams | Separate log silos make cross-agent trace correlation and enterprise FinOps reporting impossible, while a single shared project destroys IAM blast-radius isolation. Hub-and-spoke sinks let each team work in an isolated spoke project while SecOps and FinOps query one unified hub in `esm-<env>-governance-<sfx>`. |
| **One usage contract (`esmeralda.usage`) for every producer, matched on `jsonPayload.schema`** | Parsing each framework's or gateway's own log format, or matching on log names | Cloud Billing exports show aggregate SKU spend per project with a multi-hour delay and can't tell which *caller* triggered a shared A2A specialist. Framework-specific events (the old `genai_token_consumption`) only cover one framework and one log stream. A single contract, selected by its `schema` field, lets agents of any framework, Apigee, Envoy and other clouds feed the same sink, metrics and views. |
| **Bill the verified team; gateway records win over workload records** | Trusting the team a caller declares in its payload | Attribution comes from authentication, never from the payload. A caller's team counts for billing only when the identity was verified (by the gateway, or through the `principal_teams` mapping). Until callers are verified, a workload's own records (`source = workload`) are billed to the team that owns the project they were logged from (Cloud Logging sets that project from the writer's identity, not from the payload). Gateway records never use this fallback: a gateway's project is not the caller. Everything else is reported as `unattributed`. When a gateway saw the request, its tokens and identity are the primary source; workload records are the floor on `direct` hops. |
| **Pre-Created BigQuery Schemas & Views in Layer 4** | Waiting for Cloud Logging sinks to auto-create tables on first traffic before deploying SQL views | If SQL views depend on tables that only appear after an agent serves traffic, fresh environments fail `terraform apply` or require manual two-phase deployments. Pre-creating the usage landing tables and the legacy tables in Terraform lets every view deploy cleanly on Day 1. |

---

## Complete Technical Architecture & Reference

All resources below are created by the Layer 4 module [`infrastructure/modules/4-governance`](../../../infrastructure/modules/4-governance/main.tf) (`uv run esmeralda deploy --layer 4 --env <env>`, or `make deploy-governance ENV=<env>`). The Central Agent Gateway, which lives in the same module, has its own deep-dive in **[2.1 Central Agent Gateway & Private PKI](./01-central-agent-gateway.md)**.

```mermaid
flowchart TD
    subgraph Spokes["Workload Spoke Projects"]
        CX["esm-ENV-cx-agents<br/>(CX orchestrator Reasoning Engine)"]
        AICOE["esm-ENV-ai-coe-agents<br/>(AI CoE A2A specialist Reasoning Engine)"]
        GW["esm-ENV-gateway<br/>(Entry point, Apigee, optional adapter)"]
        MCP["esm-ENV-mcps<br/>(Cloud Run MCP Tools)"]
        NET["esm-ENV-net-host<br/>(Shared VPC)"]
    end

    subgraph Hub["Central Governance Hub: esm-ENV-governance"]
        SINK["Central sink per spoke<br/>(audit, stdout, Cloud Run)"]
        USINK["Usage sink per project<br/>(jsonPayload.schema = esmeralda.usage)"]

        subgraph UsageDS["BigQuery Dataset: esmeralda_usage_ENV"]
            LAND["Landing tables<br/>(one per producer log ID)"]
        end

        subgraph BigQuery["BigQuery Dataset: esmeralda_telemetry_logs_ENV"]
            UE["usage_events<br/>(flattened usage records)"]
            LEG["Legacy token events<br/>(reasoning_engine_stdout, genai_telemetry_events)"]
            PT["principal_teams + Terraform rows<br/>(vw_principal_teams: principal to team)"]
            NORM["vw_usage_normalized"]
            BILL["vw_usage_billable<br/>(gateway + workload joined on trace_id)"]
            VW1["vw_monthly_agent_chargeback"]
            VW2["vw_request_level_telemetry"]
            APIGEE_TBL["esmeralda_apigee_interactions<br/>(legacy Apigee records)"]
            VWP["vw_partner_apigee_chargeback"]
            AUDIT_TBL["cloudaudit_googleapis_com_activity"]
            VW3["vw_security_audit_trail"]
        end

        GCS["Coldline GCS Archive Bucket<br/>(7-year retention, not yet wired to a sink)"]

        subgraph Monitoring["Cloud Monitoring & Safety"]
            FIN["FinOps Token Dashboard<br/>(usage metrics, PromQL)"]
            GOLD["Golden Signals Dashboard<br/>(latency, request rates, native ADK OTel)"]
            SLO["SLOs<br/>(MCP servers and agents)"]
            ALERTS["Alert Policies & Pub/Sub<br/>(Runaway Loops, Unattributed Usage, IAM Changes)"]
            DLP["Cloud DLP Inspection Template<br/>(Email, SSN, Credit Card)"]
        end
    end

    Spokes -->|Reasoning Engine, Cloud Run, Apigee & Audit Logs| SINK
    Spokes -->|esmeralda.usage records| USINK
    SINK --> LEG & AUDIT_TBL & APIGEE_TBL
    USINK --> LAND
    LAND --> UE
    UE & LEG & PT --> NORM
    NORM --> BILL
    BILL --> VW1 & VW2
    NORM & APIGEE_TBL & PT --> VWP
    AUDIT_TBL --> VW3
    Spokes -->|Metrics scope + usage log-based metrics| Monitoring
```

---

## 1. Telemetry Ingestion & Storage Architecture

### Central Logging Sinks (`modules/1_telemetry_sinks`)

**What it is:** a Cloud Logging *sink* is a routing rule on a project that copies every log entry matching a filter to a destination (BigQuery, Cloud Storage, Pub/Sub or another log bucket).

**In Esmeralda:** two kinds of sink.

**Central telemetry sink.** `esmeralda-central-telemetry-sink-<env>` (`google_logging_project_sink.central_sinks`) is created in each of the five spoke projects: net-host, gateway, mcps, ai-coe-agents and cx-agents. Each sink writes into the governance dataset `esmeralda_telemetry_logs_<env>` with partitioned tables, and its writer identity gets `roles/bigquery.dataEditor` on that dataset.

* **Routing Filter**:
  ```hcl
  filter = "resource.type=\"aiplatform.googleapis.com/ReasoningEngine\" OR logName=~\"gen_ai\" OR logName=~\"reasoning_engine_stdout\" OR logName=~\"reasoning_engine_stderr\" OR logName=~\"esmeralda-apigee-interactions\" OR resource.type=\"cloud_run_revision\" OR logName=~\"cloudaudit.googleapis.com\""
  ```
* **Exclusions**: Debug logs (`severity < INFO`) are excluded, except usage records (`jsonPayload.schema = "esmeralda.usage"`), the legacy `genai_token_consumption` events and the legacy Apigee `apigee.gateway.interaction` records, to reduce BigQuery ingestion costs.
* **Metrics scope**: the spoke projects are also attached to the governance project's Cloud Monitoring metrics scope (`google_monitoring_monitored_project`), so dashboards and alerts in the hub can see spoke metrics.
* **Agent Gateway audit logs**: `ADMIN_READ`, `DATA_READ` and `DATA_WRITE` audit logs are enabled on the governance project for `iap`, `networkservices` and `agentregistry`, and the `_Default` log buckets have Log Analytics enabled (with a linked BigQuery dataset `default_logs_analytics` in governance).

**Usage sink.** `esmeralda-usage-sink-<env>` (`google_logging_project_sink.usage_events`) is created in the governance project and every spoke project (the Apigee organization lives in the gateway project). It writes to the dataset `esmeralda_usage_<env>`:

* **Routing Filter**: `jsonPayload.schema="esmeralda.usage"`, never a log name, so a new producer needs no sink change.
* **Landing tables**: a BigQuery sink writes one table per log ID, so Terraform pre-creates one typed, day-partitioned table per producer log ID (Layer 4 variable `usage_landing_tables`):

  | Landing table | Producer |
  | :--- | :--- |
  | `aiplatform_googleapis_com_reasoning_engine_stdout`, `..._stderr` | `esmeralda` library on Agent Engine |
  | `run_googleapis_com_stdout`, `run_googleapis_com_stderr` | Cloud Run workloads, the Envoy gateway access log |
  | `esmeralda_apigee_interactions` | Apigee `ML-interaction` MessageLogging policy (partner proxies, `usage-metering` shared flow, LLM gateway) |
  | `esmeralda_usage` | Producers writing through the Cloud Logging API (OTel collector, other clouds) |

  Cloud Logging exports dotted keys with underscores (`gen_ai."usage.input_tokens"` becomes `gen_ai.usage_input_tokens`) and every JSON number as `FLOAT`; the `usage_events` view casts. A producer writing under another log ID needs its table name added to `usage_landing_tables`; until then the sink auto-creates the table and its rows are stored but not visible in `usage_events`.

> [!NOTE]
> The list is explicit on purpose. A `dataset.*` wildcard view takes the schema of the newest table, so one auto-created table missing a column would break `usage_events`. And BigQuery only clusters on top-level columns, while every usage field sits under `jsonPayload`, so the landing tables are partitioned but not clustered.

### A2A Agent Telemetry Export (`esmeralda serve --otel-to-cloud`)

Agent Runtime's built-in telemetry switch (`GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY` / `USE_CUSTOM_TELEMETRY`) applies only to `google-adk` agents (`AdkApp`); A2A agents (`framework: a2a`) omit those variables from `agent.yaml` and get their telemetry from `esmeralda.serve.a2a_server(..., otel_to_cloud=True)`:

* **Exporters & instrumentation:** reuses ADK's `get_gcp_exporters()` and `maybe_set_otel_providers()` to export traces, logs, and request-driven metrics to the Google Cloud Telemetry API (`telemetry.googleapis.com`), then enables `GoogleGenAiSdkInstrumentor` plus `HTTPXClientInstrumentor` and `GrpcInstrumentorClient` when running on Agent Runtime (`GOOGLE_CLOUD_AGENT_ENGINE_ID`).
* **Incoming context & `TopSpanProcessor`:** extracts incoming trace context via ADK's `get_propagated_context()` so `POST /api/a2a/v1/message:send` parents from `Google-Agent-Engine-Traceparent` (instead of an unsampled platform `traceparent`) and records the platform `traceparent` as the `supportID` attribute on the top HTTP server span.
* **Cross-agent span links:** when Agent Runtime re-roots the trace at the A2A hop, `EsmeraldaTelemetryPlugin` adds an OpenTelemetry span link on the callee's invocation span pointing to the caller's W3C `traceparent` carried in A2A metadata.
* **Per-request flush:** force-flushes the tracer and logger providers off the event loop before each A2A response completes, matching `AdkApp` so spans and logs are not dropped when request-billed CPU is throttled between requests.
* **MCP hop propagation:** `esmeralda.mcp.headers_for()` injects W3C `traceparent` / `tracestate` on every MCP call (MCP SDK 2.x uses `httpx2`, outside ADK's `httpx` 1.x instrumentation), so MCP services continue the specialist's `execute_tool` trace.

### MCP Server Traces and Metrics (OTLP Export)

The MCP servers (`apps/services/*/otel_setup.py`) export OpenTelemetry traces and metrics over OTLP/gRPC straight to the Google Cloud Telemetry API (`telemetry.googleapis.com:443`), authenticated as their own workload service account (`roles/telemetry.writer`, `roles/cloudtrace.agent`, `roles/monitoring.metricWriter`). No collector sits in between. `customers` exports metrics only (its span exporter is off). Their usage records (`esmeralda.usage`, written by the caller guard) go to stdout and Cloud Logging, independent of OTLP.

To send this telemetry through an OpenTelemetry Collector instead, deploy the collector with Terraform and pass its endpoint to the service units as `otlp_endpoint` (`telemetry.otlp_endpoint` in `env.yaml`, or the collector unit's output). Only then does the `mcp-service` module set `OTEL_EXPORTER_OTLP_ENDPOINT`: `http://` means plaintext gRPC, `https://` means TLS, and no Google credentials are attached (the collector authenticates upstream). With `otlp_endpoint` empty (the default in `dev` and `prd`), the variable is not set. `make test-guards` (`tests/guards/test_otlp_endpoint_guards.py`) fails on a literal OTLP endpoint in a module, a unit, an `env.yaml` or a service's telemetry setup.

### Coldline Archive Bucket (Long-Term Retention Ready)
* **Bucket Name**: `esmeralda-telemetry-archive-<governance_project_id>`
* **Storage Class**: `COLDLINE`
* **Retention Policy**: a 2555-day (~7-year) retention policy (`retention_period = 220898400` seconds, **unlocked**) plus a lifecycle rule that deletes objects after 2555 days.

> [!NOTE]
> The sink writer identities already have `roles/storage.objectCreator` on this bucket, but **no sink routes logs to it yet**: the sinks above only target BigQuery. Archival requires adding a second sink (or a scheduled export) with the bucket as destination.

---

## 2. BigQuery Data Engine (`modules/4_finops_analytics`)

**What it is:** BigQuery is Google Cloud's serverless data warehouse. A *view* is a saved SQL query that behaves like a read-only table.

**In Esmeralda:** the dataset `esmeralda_telemetry_logs_<env>` (*"Esmeralda Telemetry & Analytics"*) in the governance project hosts the curated analytical views and sink tables below; the raw unflattened `esmeralda.usage` landing tables live in `esmeralda_usage_<env>` (*"Esmeralda Raw Usage Sinks"*). Every dataset, table, and view carries Terraform-managed descriptions, friendly names, and labels (`managed_by`, `environment`, `layer`, `domain`) so analysts opening BigQuery Studio immediately see which views are **`[START HERE]`** versus `[RAW SINK LANDING]` or `[RAW SINK / LEGACY FINOPS]`.

> [!TIP]
> **Start with the curated views, not raw landing tables:** For day-to-day FinOps, Ops, and SecOps queries, start with the **`[START HERE]`** views in `esmeralda_telemetry_logs_<env>` (`vw_monthly_agent_chargeback`, `vw_factory_hourly_cost`, `vw_partner_apigee_chargeback`, `vw_request_level_telemetry`, `vw_security_audit_trail`) or the flattened `usage_events` view. Do not query the raw landing tables in `esmeralda_usage_<env>` directly.
>
> **No unused spoke BigQuery datasets:** When centralized telemetry is configured (`central_events_dataset_id` set, the default when Layer 4 is deployed), `adk-agent` and `a2a-agent` skip creating local spoke BigQuery datasets (`<agent>_logs_<env>`) and stream events directly to `esmeralda_telemetry_logs_<env>`.

### Primary Tables

| Table ID | Created by | Partitioning & Clustering | Description |
| :--- | :--- | :--- | :--- |
| **`principal_teams`** | Terraform (empty schema), filled by tools such as the catalog compiler | None | Attribution lookup: `principal`, `principal_type` (`gcp_project`, `agent_runtime`, `spiffe`, `service_account`, `group`, `apigee_app`, `workload_identity_federation`, `oidc`), `team`, `source` (who wrote the row). `gcp_project` rows key on a project ID; the others on `caller.principal`. More columns: Layer 4 variable `principal_teams_extra_columns`. |
| **`cloudaudit_googleapis_com_activity`** | Terraform (schema), filled by the sinks | Partitioned `DAY` (`timestamp`) | Cloud Audit Activity logs for IAM, Secret Manager, and Reasoning Engine operations. |
| **`aiplatform_googleapis_com_reasoning_engine_stdout`** | Terraform (schema), filled by the central sinks | Partitioned `DAY` (`timestamp`) | Reasoning Engine stdout, including the agents' legacy `genai_token_consumption` events (historical data, still read by `vw_usage_normalized`). |
| **`genai_telemetry_events`** | Terraform | Partitioned `DAY` (`timestamp`), Clustered `(event_type, agent_id, session_id)` | Legacy unified JSON event envelope (historical data, read by `vw_usage_normalized`). |
| **`esmeralda_apigee_interactions`** | Terraform (schema), filled by the central sinks | Partitioned `DAY` (`timestamp`) | Apigee partner gateway interactions in the pre-contract `ML-interaction` shape (`event = apigee.gateway.interaction`: consumer app, verified caller identity and issuer, OTel GenAI token counts, quota counters, per-leg latency timestamps; never the API key). Historical data, read by `vw_partner_apigee_chargeback`; contract-shaped Apigee records are read from `esmeralda_usage_<env>` instead. |
| **`run_googleapis_com_requests`** | The sinks, on first log | Partitioned `DAY` | Cloud Run HTTP request logs (the MCP servers, and the Envoy adapter when enabled). |
| **`factory_agent_owners`** | Layer 4 creates it when missing, the Layer 5 `iap-egress` unit loads it from the catalog | None | Agent factory agent → the team that maintains it (`agent`, `owner_team`, `owner_cost_center`, `source`). Empty where the factory is off. |
| **`factory_hourly_spend`** | Terraform, written every hour by a scheduled query (only with an hourly factory budget) | Partitioned `DAY` (`hour`) | Agent factory spend per hour and billed team, with the team's budget and `over_budget` ([below](#5-vw_factory_hourly_cost-agent-factory-hourly-cost)). |
| **`factory_issue_outcomes`** | Terraform (schema), synced by `esmeralda factory outcomes` (manual or `factories/scion-outcomes`) | Partitioned `DAY` (`synced_at`), Clustered `(repo, team, resolved)` | GitHub issue resolution outcomes (issue state, fork PRs, merged upstream PRs, attempts, resolution timestamp) joined by `vw_factory_cost_per_issue` ([below](#6-vw_factory_cost_per_issue-agent-factory-cost-per-resolved-issue)). |

> [!NOTE]
> The `principal_teams` table is created empty. Rows declared in Terraform (Layer 4 variable `principal_teams`, `source = terraform`) are served with it through the view `vw_principal_teams`, which is what the attribution reads. Each environment's `layer-4-governance` unit maps its workload projects to their owning teams (`principal_type = gcp_project`, from the Layer 1 project outputs). The Layer 5 `iap-egress` unit writes the catalog's verified principals (`catalog/.resolved/<env>.json` `attribution.principal_teams`, with references resolved to unit outputs) as `source = catalog` rows. It replaces only those rows, in one transaction, and only when they change. A partner Apigee app is one row with `principal_type = apigee_app`, e.g. `principal = example-partner-app`, `team = example-partner`.

### Analytical Views

The FinOps views are layered, each one built on the previous:

| View | Role / Tag | Grain | What it does |
| :--- | :--- | :--- | :--- |
| **`vw_monthly_agent_chargeback`** | **`[START HERE - FinOps]`** | Month × team × agent × model | Monthly token usage, estimated USD chargeback, and context-caching savings by `billed_team`, agent, and model (below). |
| **`vw_factory_hourly_cost`** | **`[START HERE - FinOps]`** | Hour × team × agent × owner team × model | Agent factory token usage and estimated cost per hour, by `billed_team`, agent, the team that maintains the agent and model, with unattributed units kept (below). |
| **`vw_factory_cost_per_issue`** | **`[START HERE - FinOps]`** | Repo × issue × paying team | Agent factory total cost across all attempts (including failed runs), role split (`lead`/`builder`/`reviewer`), cache hit ratio, attempt count, and GitHub resolution outcome (below). |
| **`vw_factory_cost_per_issue_monthly`** | **`[START HERE - FinOps]`** | Month × paying team × primary owner team | Monthly median, p90, resolution rate, and effective cost per resolved issue built on `vw_factory_cost_per_issue` (below). |
| **`vw_partner_apigee_chargeback`** | **`[START HERE - FinOps]`** | Month × partner app × caller × proxy × model × team | Partner gateway chargeback and latency decomposition by verified partner team (below): Apigee `gateway.request` rows of `vw_usage_normalized` plus legacy `esmeralda_apigee_interactions` records. |
| **`vw_request_level_telemetry`** | **`[START HERE - Ops/FinOps]`** | One row per billable unit | Per-request cost (`request_cost_usd`), token counts (`prompt`, `completion`, `thoughts`, `cached`), session and trace IDs, plus `billed_team`, `verified`, `caller_principal` and `token_source`. |
| **`vw_security_audit_trail`** | **`[START HERE - Security]`** | One row per audit event | SecOps compliance audit filtered from `cloudaudit_googleapis_com_activity` (below). |
| **`usage_events`** | Flattened contract view | One row per usage record | Unions the raw `esmeralda_usage_<env>` landing tables into flat, typed columns (`schema_version`, `event`, `source`, `trace_id`, `workload_name`, `workload_team`, `caller_principal`, `caller_team`, `caller_verified`, `input_tokens`, ..., `tool_name`, `tool_status`, `gateway_product`, `latency_ms`, `dimensions`). |
| **`vw_principal_teams`** | Internal building block | One row per principal | The effective principal → team mapping: the `principal_teams` table plus the Terraform-declared rows. |
| **`vw_usage_normalized`** | Internal building block | One row per record, any era | Adds the legacy `genai_token_consumption` rows (stdout and `genai_telemetry_events`) mapped onto the contract's OpenTelemetry semantics (`input_tokens` includes cached, `output_tokens` includes reasoning), casts every token count to `INT64`, maps project numbers to project IDs (`caller_project_id`, `workload_project`), and adds the attribution: `verified`, `billed_team`, `attribution` (`verified`, `principal_table`, `workload`, `declared`, `unattributed`, `legacy`), `declared_team`. |
| **`vw_usage_billable`** | Internal building block | One **billable unit** per (`trace_id`, agent) | Joins the gateway and workload records of a request on `trace_id`. Tokens come from the gateway when it recorded them, else from the workload's `llm.call` records, else from legacy events (`token_source`). Identity: the verified gateway caller first. `agent.invocation` records are never billed (they roll up the calls), and while agents emit both the legacy and the contract events nothing is counted twice. |

> [!NOTE]
> All views are created by the Layer 4 deploy (`uv run esmeralda deploy --layer 4`), including on a fresh environment: Terraform pre-creates every table they read.
>
> Upgrading an environment where the sinks already created the stdout table: import it once before applying, e.g. `cd infrastructure/live/<env>/layer-4-governance && terragrunt import module.finops_analytics.google_bigquery_table.reasoning_engine_stdout projects/<governance-project>/datasets/esmeralda_telemetry_logs_<env>/tables/aiplatform_googleapis_com_reasoning_engine_stdout`.
>
> Upgrading an environment that still has the pre-contract `genai/*` log metrics: Cloud Monitoring refuses to delete a metric that an alert policy still uses, and Terraform may try to delete `genai/realtime_token_consumption` before it updates the runaway-loop alert. If the Layer 4 deploy fails with "Cannot delete metric … still used in an alerting policy", apply the alert first (`terragrunt apply -target=module.alert_policies.google_monitoring_alert_policy.runaway_loop_token_cap` in `infrastructure/live/<env>/layer-4-governance`), then deploy again.

#### 1. `vw_monthly_agent_chargeback` (FinOps Monthly TCO & Cache ROI)
Calculates monthly cost and context-caching savings per **paying team** (`billed_team`), agent and model. A caller's team counts only when it comes from authentication (`verified = TRUE`); without a verified caller, a workload's records (`source = workload`, never gateway records) are billed to the team that owns its project (`attribution = 'workload'`, `verified = FALSE`); anything else lands in `billed_team = 'unattributed'`, and `attribution` says why. The rates are **estimates hard-coded** in [`sql/vw_monthly_agent_chargeback.sql.tpl`](../../../infrastructure/modules/4-governance/sql/vw_monthly_agent_chargeback.sql.tpl) (Gemini 3.7 Flash tier); update them to match your contract:
* **Uncached Prompt Tokens**: `\$0.075` per 1M tokens
* **Cached Prompt Tokens**: `\$0.01875` per 1M tokens (one-quarter of the uncached rate in the SQL template)
* **Response & Reasoning Tokens**: `\$0.30` per 1M tokens

```sql
SELECT
  billing_month,
  billed_team,
  verified,
  agent_id,
  model,
  total_requests,
  total_llm_calls,
  total_tokens,
  cache_hit_ratio_pct,
  net_total_chargeback_usd
FROM `esm-<env>-governance-<sfx>.esmeralda_telemetry_logs_<env>.vw_monthly_agent_chargeback`
ORDER BY billing_month DESC, net_total_chargeback_usd DESC;
```

> [!IMPORTANT]
> `total_requests` counts **billable units** (one request trace through one agent), no longer individual model turns: a request that made three model calls counts once. The model-call count is in `total_llm_calls`. Token and cost totals are unchanged on legacy data. The historical columns keep their names and order; `billed_team`, `verified`, `attribution`, `workload_team`, `total_llm_calls` and `gateway_metered_requests` are appended.

#### 2. `vw_request_level_telemetry` (Per-Request Cost Breakdown)
One row per billable unit (a request through one agent): per-request costs (`request_cost_usd`), token counts (`prompt`, `completion`, `thoughts`, `cached`), `execution_path`, session and trace context, and who pays (`billed_team`, `verified`, `caller_principal`). `token_source` says whether the tokens came from the gateway, the workload or legacy events. `workload_project`, `workload_project_team`, `caller_project_id` and `declared_team` show where the record came from and what the caller claimed.

> [!NOTE]
> Agent Runtime reports project **numbers**, not IDs: the calling project the `esmeralda` library declares (`caller.declared.project_id`) is a number there. `vw_usage_normalized` maps numbers back to IDs for every project that produces usage (the governance and spoke projects, looked up by Terraform); an unknown number is kept as is and reported in `caller_project_number`.

#### 3. `vw_partner_apigee_chargeback` (Partner Gateway Chargeback)
Monthly chargeback, token consumption, quota exhaustion and latency for traffic through the Apigee partner proxies (`partner-agents`, `partner-mcp`, the `usage-metering` shared flow), one row per month, partner app (`consumer_app`), verified caller (`caller_identity`, `caller_issuer` for a cross-cloud JWT), proxy, model and paying team. Two sources, one shape:

* **Contract records**: rows of `vw_usage_normalized` with `source = gateway`, `gateway_product = apigee` and `event = gateway.request`. They keep that view's `billed_team`, `verified` and `attribution`: the partner team counts only when the gateway verified the caller (`verified`, or the Apigee app's `principal_teams` row: `principal_table`); gateway records never fall back to the gateway project's team. The contract carries only the end-to-end `latency_ms`, so the per-leg latency columns are empty for these rows. Model calls through an Apigee model gateway (`llm.call`) are internal agent usage and stay in `vw_usage_billable`.
* **Legacy records**: `esmeralda_apigee_interactions` rows with `event = apigee.gateway.interaction`. The Apigee app was authenticated by its API key, so its `principal_teams` row (`principal_type = apigee_app`) is verified attribution (`principal_table`); an app without a row is `unattributed`, and a record without an app (rejected before key verification) is `legacy`.

Tokens come only from the gateway record (never from the records of the agent behind the proxy), each request is written by one template version, and duplicate sink exports are dropped, so nothing is counted twice. Token columns are `INT64`. The historical columns keep their names and order; `billed_team`, `verified` and `attribution` are appended.

```sql
SELECT
  billing_month,
  billed_team,
  verified,
  attribution,
  consumer_app,
  proxy_name,
  total_requests,
  quota_exceeded_requests,
  total_billed_tokens,
  avg_total_e2e_latency_ms,
  estimated_cost_usd
FROM `esm-<env>-governance-<sfx>.esmeralda_telemetry_logs_<env>.vw_partner_apigee_chargeback`
ORDER BY billing_month DESC, estimated_cost_usd DESC;
```

#### 4. `vw_security_audit_trail` (SecOps Compliance Audit)
Filters audit logs for security-critical methods:
* `SetIamPolicy`: Tracks IAM role modifications and privilege escalations.
* `AccessSecretVersion`: Audits Secret Manager credential reads.
* `ReasoningEngine`: Tracks Reasoning Engine deployments, updates, and deletions.

#### 5. `vw_factory_hourly_cost` (Agent Factory Hourly Cost)
Token usage and estimated cost of the [agent factory](../5-integrations/scion-factory.md) per hour, one row per hour, paying team (`billed_team`), agent (`agent_id`, the usage record's workload), the team that maintains the agent (`owner_team`, `owner_cost_center`, from `factory_agent_owners`), model, `verified`, `attribution` and caller service account (`caller_principal`). Columns: `llm_calls`, `billable_units`, `input_tokens`, `cached_tokens`, `output_tokens`, `reasoning_tokens`, `total_tokens` and `est_cost_usd`. It is built on `vw_usage_billable`, so attribution and the price estimate are the same as in `vw_monthly_agent_chargeback`. A unit belongs to the factory when its agent is in `factory_agent_owners` or its caller is a service account of the factory project. Units without a paying team stay in the view as `billed_team = 'unattributed'`, and `attribution` says why.

```sql
SELECT hour, billed_team, agent_id, owner_team, model, llm_calls, input_tokens, cached_tokens, output_tokens,
  ROUND(est_cost_usd, 6) AS est_cost_usd, verified
FROM `esm-<env>-governance-<sfx>.esmeralda_telemetry_logs_<env>.vw_factory_hourly_cost`
WHERE hour >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 DAY)
ORDER BY hour DESC, est_cost_usd DESC;
```

**Hourly budget per paying team.** `monitoring_config` in `infrastructure/live/<env>/env.yaml` sets it, in estimated USD per hour: `factory_hourly_budget_usd` (every billed team, `unattributed` included) and `factory_hourly_budget_team_usd` (per-team overrides, e.g. `{ "esmeralda-contributors" = 2 }`); `0` means no budget. With no budget at all (the prd default), nothing below is created. dev sets a small budget (`0.10`) so a factory run trips it. With a budget, Layer 4 adds:

* a BigQuery scheduled query (`esmeralda-factory-hourly-spend-<env>`, Data Transfer Service, every hour) that runs as its own service account (`esmeralda-spend-<env>`: reads both governance datasets, writes only `factory_hourly_spend`). It rolls the view up per hour and billed team for the last three complete hours into `factory_hourly_spend`, so late usage records still land, then checks the hour that just ended. When a team spent more than its budget, the run fails with a message that starts with `ESMERALDA_FACTORY_BUDGET_EXCEEDED` and names the hour, each team, its spend, its budget and its call count;
* the alert **Agent Factory Hourly Spend Over Budget** (below), a log-match condition on that failure.

The check runs in BigQuery, not on a log-based metric. The gateway usage records carry tokens but not the paying team, which comes from the `principal_teams` join, and not the cost. A metric would also count both the gateway record and the workload record of the same request.

#### 6. `vw_factory_cost_per_issue` (Agent Factory Cost per Resolved Issue)
Joins gateway-metered `usage_events` (`event = 'llm.call'`, `source = 'gateway'`, filtered to factory runs with `run_issue` / `run_root`), `vw_principal_teams`, `factory_agent_owners`, and `factory_issue_outcomes` using the same Gemini 3.7 Flash list-price rates as `vw_factory_hourly_cost` (`\$0.075` / 1M uncached input, `\$0.01875` / 1M cached input, `\$0.30` / 1M output and reasoning). Each row reports one `(repo, issue_number, billing_team)` with total spend across **all attempts** (`total_est_cost_usd`, including failed runs), `cost_per_resolved_issue_usd`, role breakdown (`lead_cost_usd`, `builder_cost_usd`, `reviewer_cost_usd`, `other_cost_usd`), `cache_hit_ratio_pct`, `total_llm_calls`, `attempt_count`, and `resolved` status. The companion view `vw_factory_cost_per_issue_monthly` rolls this up by `billing_month`, `billing_team`, and primary `owner_team` with median, p90, and `effective_cost_per_resolved_issue_usd`.

```sql
SELECT billing_month, billing_team, owner_team, total_issues, resolved_issues,
  ROUND(effective_cost_per_resolved_issue_usd, 4) AS effective_cost_usd,
  ROUND(median_cost_per_resolved_issue_usd, 4) AS median_usd,
  ROUND(p90_cost_per_resolved_issue_usd, 4) AS p90_usd
FROM `esm-<env>-governance-<sfx>.esmeralda_telemetry_logs_<env>.vw_factory_cost_per_issue_monthly`
ORDER BY billing_month DESC, total_est_cost_usd DESC;
```

### Agent Analytics Events and Views (`modules/8_agent_analytics_views`)

Agents that run the ADK BigQuery Agent Analytics plugin (today `order-ops-specialist`, set up in `apps/agents/<agent>/plugins/bq_analytics.py`) stream one row per agent event (user message, LLM request and response, tool calls, agent transfers, A2A interactions...) into `esmeralda_telemetry_logs_<env>.<agent with underscores>_events`. The agent modules set `EVENTS_PROJECT_ID`, `EVENTS_DATASET_ID` and `EVENTS_TABLE_ID`; the plugin creates the table on the agent's first start (partitioned by `timestamp`, clustered by `event_type`, `agent`, `user_id`) and writes through the Storage Write API. The agent identity only holds `roles/bigquery.dataEditor` on the governance project.

The plugin can also create one view per event type, but it does that with `CREATE OR REPLACE VIEW` query jobs at every start, which would need `roles/bigquery.jobUser` on the governance project. That role can only be granted per project, so it would let the agent run SQL over every governance dataset. The agents therefore run the plugin with `create_views=False`, and Layer 4 creates the same views in Terraform:

* **Names:** `v_<agent with underscores>_<event type>`, for example `v_order_ops_specialist_llm_response` or `v_order_ops_specialist_tool_completed`, one per event type the plugin defines (27 in google-adk 2.14). The agent prefix keeps several agents' views apart in the shared dataset.
* **Columns:** the plugin's own: the common columns (`timestamp`, `event_id`, `event_type`, `agent`, `session_id`, `invocation_id`, `user_id`, `trace_id`, `span_id`, `parent_span_id`, `status`, `error_message`, `is_truncated`) plus the event's JSON payload unnested into typed columns (for `LLM_RESPONSE`: `usage_prompt_tokens`, `usage_completion_tokens`, `total_ms`, `ttft_ms`, `model_version`, `finish_reason`...). They are copied from google-adk into `event_views.json`; `tests/governance/test_agent_analytics_views.py` fails when the installed google-adk defines different views (refresh the file as its docstring says, then re-apply Layer 4).
* **Which agents:** the Layer 4 input `agent_event_tables` in `infrastructure/live/<env>/layer-4-governance/terragrunt.hcl`. A new agent that runs the plugin sets `create_views=False` and adds its `<agent>_events` table there.
* **New environments:** BigQuery can't create a view over a table that doesn't exist yet, so Terraform only plans the views of the configured tables that already exist (the `agent_event_tables_missing` output lists the others). Re-apply Layer 4 after the first deploy of an agent that writes events: `uv run esmeralda deploy --layer 4 --env <env>`.

```sql
SELECT agent, model_version, COUNT(*) AS responses, SUM(usage_total_tokens) AS tokens, AVG(ttft_ms) AS avg_ttft_ms
FROM `esm-<env>-governance-<sfx>.esmeralda_telemetry_logs_<env>.v_order_ops_specialist_llm_response`
WHERE timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 1 DAY)
GROUP BY agent, model_version;
```

---

## 3. Log-Based Metrics & Cloud Monitoring Dashboards (`modules/3_alert_policies`)

**What it is:** a *log-based metric* turns matching log entries into a Cloud Monitoring time series (a counter or a distribution of an extracted value). Dashboards and alert policies can then use it like any built-in metric.

**In Esmeralda:** every FinOps metric keys on `jsonPayload.schema="esmeralda.usage"`, so it covers every producer. Usage metrics are created in the governance project **and** every spoke project; security metrics only in the governance project.

| Metric (`logging.googleapis.com/user/...`) | Source / filter | Labels |
| :--- | :--- | :--- |
| `usage/input_tokens`, `usage/output_tokens`, `usage/cached_tokens`, `usage/reasoning_tokens` | Usage records with that token count > 0 (distribution of the per-record count) | `caller_team`, `verified`, `workload`, `workload_team`, `model`, `source`, `event` |
| `usage/tool_calls` | Usage records with `event = "tool.call"` | `tool`, `server`, `status`, `workload`, `caller_team` |
| `usage/unattributed_records` | Usage records without `caller.verified = true` (every runtime, for reference) | `workload`, `source`, `event`, `caller_team` |
| `usage/unattributed_guarded_records` | The same, from guarded workloads only (`workload.runtime` other than `agent_engine`); read by the alert and the dashboard tile | `workload`, `source`, `event`, `caller_team` |
| `attribution/gateway_unattributed_decisions` (governance project, created by the Layer 5 `iap-egress` unit) | Agent Gateway (IAP egress) decisions on agents and MCP servers that granted a principal missing from the catalog's `principal_teams` rows (decisions on external endpoint entries are not counted yet; the catalog compile already refuses an external caller list with a member that has no row) | `target` |
| `security/iam_privilege_changes`, `security/secret_access_operations`, `security/reasoning_engine_deployments` | Cloud Audit Logs (`SetIamPolicy`, `AccessSecretVersion`, `ReasoningEngine`) | |

In PromQL a log-based metric is `logging_googleapis_com:user_<name>` with `/` replaced by `_`, and a distribution's total is its `_sum` series, e.g. `sum by (caller_team) (increase(logging_googleapis_com:user_usage_input_tokens_sum[1h]))`.

Two dashboards are provisioned in the governance project. Get their IDs with `uv run esmeralda status --env <env> --unit layer-4-governance --output golden_signals_dashboard_id` (or `finops_dashboard_id`).

### 1. `[Esmeralda <env>] FinOps - Real-Time Token Budget & Usage`
All tiles are PromQL over the usage metrics:
1. **Tokens per Minute by Caller Team** (input + output, split by `verified`)
2. **Tokens per Minute by Workload & Model**
3. **Prompt Cache Hit Token Savings over Time** (`usage/cached_tokens`)
4. **Reasoning (Thinking) Tokens over Time** (`usage/reasoning_tokens`)
5. **Tool Calls per Minute by Tool & Status** and **by MCP Server** (`usage/tool_calls`)
6. **P99 Input Tokens per Call (Runaway Loop Detector)** (`histogram_quantile` on `usage/input_tokens`)
7. **Unattributed Usage Records (expected: 0)** (guarded workloads: `usage/unattributed_guarded_records`)

### 2. `[Esmeralda <env>] Agent Platform - Golden Signals & Health`
* **Widgets**: Cloud Run latencies, Cloud Run request volume & HTTP status, Reasoning Engine query rates & 429s, Cloud Run instance count, the entry point's request rate by response code class (internal Application Load Balancer metrics), and Agent Engine query latency P95.
* **Native ADK OpenTelemetry tiles** (PromQL; series land as `prometheus.googleapis.com/<name>/histogram`): agent invocation duration P95 by `gen_ai.agent.name`, tool executions by agent and tool (`gen_ai.execute_tool.duration_count`), model tokens per agent (`adk.experimental.invoke_agent.total_tokens_sum`) and client tokens by model and token type (`gen_ai.client.token.usage_sum`). These feed the ops view only; FinOps uses the usage records.

> [!NOTE]
> The former synthetic uptime check of the ingress gateway was removed: it targeted an internal host, which a public uptime check can't reach. The entry point request-rate tile replaces it.

---

## 4. Alert Policies, SLOs & DLP Safety (`modules/3_alert_policies`, `modules/2_dlp_inspection`)

### Automated Alert Policies

**What it is:** a Cloud Monitoring *alert policy* evaluates a metric condition and notifies one or more *notification channels* when it is breached.

**In Esmeralda:** `monitoring_config` in `infrastructure/live/<env>/env.yaml` drives the alerts below (every key has a default, so a missing key keeps today's behavior):
* **Notification channels**: an email channel (address from the operator's `ESMERALDA_ALERT_EMAIL`, never from the repo), a Pub/Sub channel on topic `esmeralda-monitoring-alerts-<env>` (for automated remediation), and the existing channels listed in `notification_channels` (full resource names, e.g. a Slack or PagerDuty channel: "extra" in the table). Layer 4 doesn't create the extra channels.
* **Thresholds**: `token_anomaly_threshold_5m` (default 500,000 tokens), `p95_latency_threshold_ms` (default 10,000 ms; whole milliseconds) and `error_rate_threshold_pct` (default 2.0% 5xx, Envoy gateway alert only).
* **Toggles**: `enable_tco_volume_alerts` (token rate-of-change alert) and `enable_reasoning_engine_alerts` (Reasoning Engine quota alert), both on by default.
* **Factory hourly budget**: `factory_hourly_budget_usd` and `factory_hourly_budget_team_usd` ([above](#5-vw_factory_hourly_cost-agent-factory-hourly-cost)).

| Alert Policy (`[Esmeralda <env>] ...`) | Condition | Channels |
| :--- | :--- | :--- |
| **Runaway Agent Loop - Token Budget Exceeded** | P99 of `usage/input_tokens` (per model call or gateway request) > `runaway_loop_token_threshold` (50,000 in dev) for 60s | Email + Pub/Sub + extra |
| **Reasoning Engine High Query Rate / 429 Quota** | Reasoning Engine `request_count` rate > 80 for 3 min. Only with `enable_reasoning_engine_alerts` | Email + Pub/Sub + extra |
| **High P95 Latency (>10s)** | Cloud Run `request_latencies` P95 > `p95_latency_threshold_ms` for 5 min (the title follows the threshold, e.g. `>5s` in prd) | Email + extra |
| **Token Rate-of-Change Anomaly (>300% Spike)** | PromQL: input + output tokens over 5 min (all producers) > `token_anomaly_threshold_5m` (2,000,000 in prd). Only with `enable_tco_volume_alerts` | Email + Pub/Sub + extra |
| **Unattributed Usage - Records Without a Verified Caller** | Any `usage/unattributed_guarded_records` in 5 min (expected: 0): guarded workloads only (not Agent Runtime). On by default (`alert_on_unattributed_usage`) | Email + Pub/Sub + extra |
| **Gateway Attribution - Principal Without a Team** | Any `attribution/gateway_unattributed_decisions` in 5 min (expected: 0): an Agent Gateway decision let through a principal that has no `principal_teams` row. Created by the Layer 5 `iap-egress` unit, follows `alert_on_unattributed_usage` | Email + Pub/Sub + extra |
| **Agent Factory Hourly Spend Over Budget** | Log match: the hourly factory spend scheduled query failed with `ESMERALDA_FACTORY_BUDGET_EXCEEDED` (a billed team spent more than its hourly budget in the hour that just ended; at most one notification per hour). Only with a factory hourly budget (`monitoring_config`, [above](#5-vw_factory_hourly_cost-agent-factory-hourly-cost)) | Email + Pub/Sub + extra |
| **SecOps - Privilege Escalation & IAM Modification Alert** | Any `security/iam_privilege_changes` event | Email + Pub/Sub + extra |

> [!IMPORTANT]
> Unattributed usage is checked where the caller can be verified. A guarded workload (an MCP server on Cloud Run with the catalog caller guard, or a workload on GKE or another cloud) records `caller.verified = true` for every allowed caller, so any record without it counts. Agents on Agent Runtime never receive the caller's credential: their records always say `caller.verified = false`, so they are excluded from that count. Their hops are checked at the Agent Gateway instead, through the gateway decision count. See [5.3 §5](../5-multi-cloud/03-unified-observability-and-chargeback.md#5-verified-attribution-on-internal-hops-end-to-end).

> [!NOTE]
> Secret access and Reasoning Engine deployments are tracked as metrics and in `vw_security_audit_trail`, but have no alert policy. The Pub/Sub topic has no subscriber in the IaC yet.
>
> When the optional Envoy adapter is enabled (`envoy` in `gateways.enabled`), Layer 4 also creates a 5xx-ratio alert (threshold `error_rate_threshold_pct`) and a token-fetch-failure alert for `envoy-gateway-<env>`, and excludes it from the P95 latency alert. The default `direct` backend has no proxy of its own, so it adds no alert.

### Service Level Objectives (SLOs)

**What it is:** an *SLO* is a reliability target over a time window (e.g. "99.5% of requests succeed over 30 days"); the shortfall you may still afford is the *error budget*.

**In Esmeralda:** custom monitored services with request-based SLIs, all on a 30-day rolling window, evaluated over the governance metrics scope (goals and thresholds in the Layer 4 variable `slo_config`):

| Service | SLO | Metric |
| :--- | :--- | :--- |
| `esmeralda-entrypoint-<env>` (the entry point's regional internal Application Load Balancer, forwarding rule `ilb-esmeralda-rule-<env>`) | `availability`: 99.9% of requests not answered with a 5xx (`entrypoint_availability_goal`) | `loadbalancing.googleapis.com/https/internal/request_count` (`response_code_class = 500` is bad) |
| `esmeralda-mcp-<name>-<env>`, one per MCP server in `slo_mcp_services` (Cloud Run service `<name>-<env>`) | `availability`: 99.5% non-5xx requests; `latency`: 95% under 5,000 ms | `run.googleapis.com/request_count`, `run.googleapis.com/request_latencies` |
| `esmeralda-agents-<env>` (all Agent Engine agents) | `availability`: 99.5% non-5xx queries; `latency`: 95% under 10,000 ms (end to end, streamed queries included) | `aiplatform.googleapis.com/reasoning_engine/request_count`, `.../request_latencies` |

> [!NOTE]
> The former platform SLOs pointed at `support-assistant` as a Cloud Run service, but it runs on Agent Engine, so they never had data. The agent SLOs now use the Agent Engine platform metrics, which every Reasoning Engine emits whatever its framework.
>
> The entry point SLO measures what every caller of `*.<domain>` sees, whatever the backend (direct, an adapter or Apigee), so its goal is stricter than a single MCP server's or agent's. Like every goal here, it is a starting point, not a measured baseline yet.

The private test VM runs a probe every minute so operators can detect entry point failures during quiet periods. The probe resolves both the root name and a subdomain covered by the wildcard DNS record. For each name it checks that the TLS listener presents a certificate trusted by the internal CA and that it connected to the reserved IP. It stops after the TLS handshake, leaving request-based SLOs to measure actual requests. Use `make test-gateway` to check individual routes and workloads.

The VM reports `custom.googleapis.com/esmeralda/entrypoint_probe_success` to Cloud Monitoring. The governance notification channels receive alerts for five minutes of failed probes, or ten minutes without a sample once the probe has started reporting. On an existing test VM, run `sudo google_metadata_script_runner startup` after applying the updated unit to install the timer immediately. Check its logs with `journalctl -u esmeralda-entrypoint-probe.service`.

### Cloud Data Loss Prevention (DLP) PII Template

**What it is:** a Cloud DLP *inspect template* is a reusable definition of which sensitive data types (*infoTypes*) to look for, and at what confidence.

**In Esmeralda:**
* **Template**: "Esmeralda Telemetry PII Inspection Template" in the governance project. Its generated ID is the Layer 4 output `dlp_inspect_template_id`.
* **Inspected infoTypes**: `EMAIL_ADDRESS`, `CREDIT_CARD_NUMBER`, `US_SOCIAL_SECURITY_NUMBER`.
* **Likelihood Threshold**: `LIKELY`.
* The template is available for DLP inspection jobs; it is **not** applied automatically to the log sinks.

---

## 5. Central Agent Gateway & Model Armor Guardrails (`modules/6_agent_gateway`, `modules/5_model_armor`)

**Agent Gateway** is a Google-managed egress proxy: every outbound call from the two Reasoning Engines (Gemini, MCP tools, the A2A specialist) is transparently routed through `esmeralda-agent-egress-gateway-<env>` in the governance project. The full design (identity, registry, certificates, BYOC) is in **[2.1 Central Agent Gateway & Private PKI](./01-central-agent-gateway.md)**; this section only covers its governance and observability touchpoints.

```mermaid
flowchart LR
    RE["Vertex AI Reasoning Engine<br/>(identity_type: AGENT_IDENTITY)"]
    AGW["Central Agent Gateway<br/>(AGENT_TO_ANYWHERE)"]
    IAP["IAP REQUEST_AUTHZ<br/>(roles/iap.egressor on registry entry)"]
    MA["Model Armor<br/>(CONTENT_AUTHZ, off by default)"]
    LOG["Cloud Logging<br/>(gateway_requests, governance project)"]
    Gemini["Foundation Model<br/>(Gemini)"]

    RE -->|1. Outbound call, SPIFFE Agent Identity| AGW
    AGW -->|2. Authorize| IAP
    AGW -.->|3. Optional content inspection| MA
    AGW -->|4. Request log| LOG
    AGW -->|5. Forward authorized request| Gemini
```

### Key Gateway Controls & Security Features:
1. **SPIFFE Agent Identity Authorization (`roles/iap.egressor`)**:
   * Each engine runs with its own Agent Identity; Esmeralda grants roles per team project (`principalSet://agents.global.org-<ORG_ID>.system.id.goog/attribute.platformContainer/aiplatform/projects/<PROJECT_NUMBER>`).
   * The gateway is deny-by-default: it forwards a request only if the hostname is registered in Agent Registry and IAP confirms the identity holds `roles/iap.egressor` on that entry.
2. **Model Armor Guardrails**:
   * Two templates are deployed: `esmeralda-prompt-guardrails-<env>` (prompt injection & jailbreak, malicious URIs, RAI filters) and `esmeralda-response-guardrails-<env>`.
   * Gemini calls are screened by Vertex AI built-in Model Armor (a floor setting on each agent project) when `governance.model_armor.model_calls` is `inspect` or `enforce`. With `enable_cloud_logging`, findings go to Cloud Logging in the agent projects.
   * The gateway's `CONTENT_AUTHZ` extension, which sends decrypted unary MCP `tools/call` and agent card payloads to Model Armor, follows `governance.model_armor.gateway` (off by default). Sanitize results are logged in the governance project (`modelarmor.googleapis.com/sanitize_operations`). Coverage and limits: [Model Armor](./01-central-agent-gateway.md#35-model-armor-model-calls-and-optional-content_authz).
3. **Gateway Request Logs**:
   * Every gateway decision (host, status, allow/deny) is logged in the governance project: `gcloud logging read 'logName:"gateway_requests"' --project=<governance-project-id>`.
   * Token counts for FinOps come from `esmeralda.usage` records (sections 1 to 3): the agents' own records today, and gateway records when a gateway on the hop writes them (Agent Gateway request logs would need an adapter view).

---

**Next Subsection:** We have seen how Layer 4 governs outbound connections, authorizes each target per agent, and streams FinOps telemetry into BigQuery. How do platform engineers—and their AI coding assistants—actually operate this platform day to day without drowning in raw Terraform output or accidentally destroying stateful infrastructure? Turn to **[2.4 Day-2 Operations with the `esmeralda` CLI & MCP Server](./04-operating-with-agents.md)**.
