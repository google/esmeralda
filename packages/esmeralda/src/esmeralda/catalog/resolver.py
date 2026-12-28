# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Resolve the catalog for an environment, compile it for Terraform, and describe it.

Merge rules (details in :mod:`esmeralda.catalog.merge`):

* The first enabled source is ``files``. Inside it, an entry (team, caller, target, team profile) or
  a policy leaf defined twice is an error.
* Only ``files`` may set authorization data (callers and grants, identities, policy, teams and cost
  centres, ``google_apis``, ``user_credential``, ``deploy.unit``, ...). Other sources contribute
  inventory and attribution metadata within the capability allowlist of their type; anything else
  fails. A catalog file adopts an external entry only through a ``deploy.registry`` pin.
* Field strategies: ``strict`` (every contributor must agree) or ``first`` (earlier source wins, the
  loser is recorded in provenance).
* ``environments/<env>.yaml`` ``overrides`` are applied last: maps merge, lists replace, ``null``
  deletes the key.
* ``policy.defaults`` fill ``gateway``, ``user_credential`` and ``observability`` fields that a
  target leaves unset (resolved view only).
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from esmeralda.catalog.merge import apply_override_provenance, merge_layers, target_pins
from esmeralda.catalog.schema import (
    SCHEMA,
    SCHEMA_VERSION,
    CatalogError,
    check_header,
    load_schema,
    load_yaml,
    validate,
)
from esmeralda.catalog.snapshot import SnapshotSource, fetch_command
from esmeralda.catalog.sources import Layer, Source, build_sources

CATALOG_DIR = Path("catalog")
SOURCES_FILE = "sources.yaml"

# Targets that run a workload with its own identity, so they can also be callers.
WORKLOAD_KINDS = frozenset({"a2a", "adk"})
# Targets the layer-5 units deploy and the entry point serves (the Terraform `catalog` map).
COMPILED_KINDS = frozenset({"mcp", "a2a", "adk"})
# The serving token each deployed kind requires (Cloud Run IAM vs Agent Runtime).
EXPECTED_TOKEN = {"mcp": "id", "a2a": "access", "adk": "access"}
# Agent Registry entries that get a per-target Agent Gateway policy, by IAP_TARGET_POLICIES_JSON group.
IAP_GROUPS = {"mcp": "mcp_servers", "a2a": "agents"}
# `managed: false` targets compiled into Agent Registry entries: kind -> (entry type, protocol binding).
EXTERNAL_REGISTRY = {
    "http": ("endpoint", "HTTP_JSON"),
    "model": ("endpoint", "HTTP_JSON"),
    "mcp": ("mcp_server", "JSONRPC"),
    "a2a": ("agent", "HTTP+JSON"),
}
# IAP_TARGET_POLICIES_JSON group of each Agent Registry entry type.
REGISTRY_GROUPS = {"endpoint": "endpoints", "mcp_server": "mcp_servers", "agent": "agents"}
# Every group of the compiled iap_egress lists, always present (possibly empty).
IAP_EGRESS_GROUPS = ("agents", "endpoints", "mcp_servers")
# Placeholders an external endpoint may use instead of environment-specific literals; the registering
# unit substitutes them from layer outputs ({domain}: layer 2 entrypoint_domain, {region}: env.yaml).
ENDPOINT_PLACEHOLDERS = frozenset({"domain", "region"})
# Google API hosts: registered by layer 4 from the catalog `google_apis` declarations, never as a
# per-target external entry.
SYSTEM_HOST_SUFFIX = "googleapis.com"


@dataclass(frozen=True)
class GoogleApi:
    """A Google API an agent may reach through the Agent Gateway (one Agent Registry entry)."""

    service_id: str  # Agent Registry service id; {region} is the environment's region
    host: str  # exact hostname the clients call; {region} as above
    display_name: str
    description: str  # why agents call it; the registry entry adds "Used by: <agents>."
    protocol_binding: str = "HTTP_JSON"


# The Google APIs the catalog may declare (policy.agent_gateway.google_apis.baseline and each agent's
# google_apis), by catalog name. Only hostnames that exist and serve the API: no mTLS, multi-region
# or REP variants (agents pin GOOGLE_API_USE_MTLS_ENDPOINT=never, so they never call *.mtls hosts).
# Layer 4 registers each declared API with both https://<host> and https://<host>:443 interfaces
# (gRPC clients send host:443 as the authority). Keep the service ids stable: renaming one
# replaces a live registry entry and its policy. The description says which client calls the API
# and why; it becomes the registry entry's description, followed by the agents that declare it.
GOOGLE_APIS: dict[str, GoogleApi] = {
    "aiplatform": GoogleApi(
        "aiplatform", "aiplatform.googleapis.com", "Vertex AI Platform",
        "Gemini model calls (generateContent) from agents through the Vertex AI global endpoint.",
    ),
    "aiplatform_runtime_region": GoogleApi(
        "{region}-aiplatform", "{region}-aiplatform.googleapis.com", "Vertex AI Platform Regional",
        "Regional Vertex AI / Agent Runtime APIs: the agent's managed sessions (VertexAiSessionService) on "
        "every request, and regional Vertex AI calls such as models in the runtime region.",
    ),
    "bigquery": GoogleApi(
        "bigquery", "bigquery.googleapis.com", "BigQuery",
        "BigQuery Agent Analytics plugin setup: checks or creates the events table (table reads and "
        "updates, no query jobs), at agent startup. Its analytics views are created by layer 4 Terraform.",
    ),
    "bigquerystorage": GoogleApi(
        "bigquerystorage", "bigquerystorage.googleapis.com", "BigQuery Storage",
        "Streams agent analytics events from the BigQuery Agent Analytics plugin to BigQuery through the "
        "Storage Write API (gRPC AppendRows).",
        protocol_binding="GRPC",
    ),
    "cloudresourcemanager": GoogleApi(
        "cloudresourcemanager", "cloudresourcemanager.googleapis.com", "Cloud Resource Manager",
        "Project lookup (GetProject) at agent startup by the agent framework's Google Cloud telemetry "
        "exporters, to detect the Google Cloud resource they report.",
    ),
    "cloudtrace": GoogleApi(
        "cloudtrace", "cloudtrace.googleapis.com", "Cloud Trace",
        "Cloud Trace API, for agents that export traces with a Cloud Trace exporter instead of OpenTelemetry "
        "(OTLP) to the telemetry API.",
    ),
    "iamcredentials": GoogleApi(
        "iamcredentials", "iamcredentials.googleapis.com", "IAM Credentials",
        "Credential calls of the Google auth libraries for the agent's runtime identity (regional access "
        "boundary lookups), and service account impersonation (generateIdToken, generateAccessToken) when "
        "an agent sets the deprecated SERVICE_ACCOUNT_EMAIL opt-in.",
    ),
    "logging": GoogleApi(
        "logging", "logging.googleapis.com", "Logging",
        "Cloud Logging API, for agents that write logs with a Cloud Logging client instead of OpenTelemetry "
        "(OTLP) to the telemetry API.",
    ),
    "monitoring": GoogleApi(
        "monitoring", "monitoring.googleapis.com", "Monitoring",
        "Cloud Monitoring API, for agents that write metrics with a Cloud Monitoring client instead of "
        "OpenTelemetry (OTLP) to the telemetry API.",
    ),
    "secretmanager": GoogleApi(
        "secretmanager", "secretmanager.googleapis.com", "Secret Manager",
        "Secret Manager API, for agents that read secrets at runtime.",
    ),
    "storage": GoogleApi(
        "storage", "storage.googleapis.com", "Cloud Storage",
        "Offloads large or multimodal analytics payloads from the BigQuery Agent Analytics plugin to Cloud "
        "Storage.",
    ),
    "telemetry": GoogleApi(
        "telemetry", "telemetry.googleapis.com", "Telemetry",
        "Exports agent traces, logs and metrics (OpenTelemetry, OTLP) to Google Cloud Observability.",
    ),
}
# Agent Registry `Service.description` limit (characters). Every entry Esmeralda registers carries a
# description generated from the catalog (the entry's own text plus "Used by: <callers>.").
REGISTRY_DESCRIPTION_MAX = 2048
# Catalog description limit of a target with a registry entry: leaves room for the "Used by" suffix.
TARGET_DESCRIPTION_MAX = 1024
# Who holds roles/iap.egressor on a compiled Google API entry: `baseline` (every agent runtime: layer
# 4 grants the agent projects, so a replaced engine can start before its new identity is granted) or
# `callers` (only the agents that declare it: the iap-egress unit grants their Agent Identity).
GOOGLE_API_GRANTS = ("baseline", "callers")
# Agent unit output holding the agent's Agent Identity principal (principal://...).
WORKLOAD_PRINCIPAL_OUTPUT = "agent_identity_principal"
# Units whose service-account outputs the iap-egress unit maps (identity_refs); agent principals aside.
IAP_REF_SOURCES = frozenset({"layer-3-security"})
# Environments where policy.attribution.unmapped_caller may be `flag` unless the policy lists others.
DEFAULT_FLAG_ENVIRONMENTS = ("dev",)
# Targets that serve requests in a process the caller guard can run in (Cloud Run MCP, A2A servers).
GUARDED_KINDS = frozenset({"mcp", "a2a"})
# principal_teams.principal_type per catalog identity type (the governance table's principal_type values).
PRINCIPAL_TYPE = {
    "service_account": "service_account",
    "spiffe": "spiffe",
    "group": "group",
    "apigee_app": "apigee_app",
    "federated": "oidc",
}
# principal_type of an agent's Agent Identity principal (principal://.../reasoningEngines/<id>).
AGENT_PRINCIPAL_TYPE = "agent_runtime"
# Runtimes whose adopted registry entries compile (grant and derived principal). Cloud Run and GKE
# adoption is future work: adopting such an entry fails the resolve, so nothing is granted silently.
ADOPTABLE_RUNTIMES = frozenset({"agent_runtime"})
# Reference of an adopted agent's derived principal (``adopted/<target>:agent_identity_principal``):
# the iap-egress unit computes its value from ``adopted_targets`` (trust domain, project number).
ADOPTED_REF = "adopted/{name}:" + WORKLOAD_PRINCIPAL_OUTPUT
# Agent Runtime engine resource of an adopted entry (snapshot form: the project number is a layer-1
# alias placeholder, the location usually {region}).
_ENGINE_RESOURCE = re.compile(
    r"^//aiplatform\.googleapis\.com/projects/\{project_number:(?P<project>[a-z][a-z0-9_-]{0,62})\}"
    r"/locations/(?P<location>\{region\}|[a-z0-9-]+)/reasoningEngines/(?P<engine>[0-9]+)$"
)
# URLs an adopted Agent Runtime engine is reached on (the Vertex AI REST surface), per API version:
# its sub-resources (`/`: A2A, sessions, ...) and the :query / :streamQuery methods.
ENGINE_API_VERSIONS = ("v1", "v1beta1")
ENGINE_URL_SUFFIXES = ("/", ":query", ":streamQuery")


@dataclass
class Resolved:
    """A resolved catalog: the document (``esmeralda.catalog`` ``resolved`` shape) plus provenance.

    ``origins`` maps ``(section, name)`` to where the entry came from (a repo path for files);
    ``adopted`` maps each target adopted through a pin (``deploy.registry``, ``backstage``) to the
    source of its first pin, ``adopted_by`` to the sources of all its pins;
    ``warnings`` are non-fatal notes (an optional source resolved without its snapshot);
    ``findings`` are where a source's data disagrees with the catalog files (``{kind, source,
    subject, detail}``, see :meth:`Source.findings`), kept when ``label_mismatch`` is ``warn``;
    ``suggestions`` are hints for a human (for example Backstage ``consumesApis``, never a grant;
    see :meth:`Source.suggestions`): ``catalog diff`` lists them, they never fail the resolve.
    """

    env: str
    document: dict[str, Any]
    origins: dict[tuple[str, str], str] = field(default_factory=dict)
    adopted: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    gateway_warnings: list[str] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    adopted_by: dict[str, list[str]] = field(default_factory=dict)
    suggestions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def teams(self) -> dict[str, Any]:
        return self.document["teams"]

    @property
    def callers(self) -> dict[str, Any]:
        return self.document["callers"]

    @property
    def targets(self) -> dict[str, Any]:
        return self.document["targets"]

    @property
    def factory_agents(self) -> dict[str, Any]:
        return self.document.get("factory_agents") or {}

    @property
    def policy(self) -> dict[str, Any]:
        return self.document["policy"]

    @property
    def inventory(self) -> dict[str, Any]:
        return self.document.get("inventory") or {}

    @property
    def provenance(self) -> dict[str, Any]:
        return self.document.get("provenance") or {}


# ------------------------------------------------------------------------------------------
# merging (across sources: esmeralda.catalog.merge)
# ------------------------------------------------------------------------------------------


def _override(base: Any, patch: Any) -> Any:
    """Environment override: maps merge, lists and scalars replace, ``None`` deletes."""
    if not isinstance(base, dict) or not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(base)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = _override(base[key], value) if key in base else copy.deepcopy(value)
    return out


def _apply_defaults(targets: dict[str, Any], defaults: dict[str, Any]) -> None:
    for target in targets.values():
        if "gateway" in defaults and "gateway" not in target:
            target["gateway"] = defaults["gateway"]
        for key in ("user_credential", "observability"):
            if key in defaults:
                merged = copy.deepcopy(defaults[key])
                merged.update(target.get(key) or {})
                target[key] = merged


# ------------------------------------------------------------------------------------------
# cross-reference checks
# ------------------------------------------------------------------------------------------


def _is_compiled(target: dict[str, Any]) -> bool:
    return not target.get("example") and target["kind"] in COMPILED_KINDS and "unit" in target["deploy"]


_ENDPOINT = re.compile(r"^https://(?P<host>[^/:?#]+)(?::(?P<port>[0-9]{1,5}))?(?P<path>/[^?#]*)?$")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")


def endpoint_host(endpoint: str) -> str:
    """Host of an external endpoint, placeholders kept (``apigee.{domain}``); empty if malformed."""
    match = _ENDPOINT.match(endpoint)
    return match["host"] if match else ""


def _is_system_endpoint(target: dict[str, Any]) -> bool:
    """A ``managed: false`` target on a Google API host: a layer-4 Google API entry, granted to the
    agents that declare the API (``google_apis``), never an external entry of its own."""
    host = endpoint_host(target["deploy"].get("endpoint", ""))
    return host == SYSTEM_HOST_SUFFIX or host.endswith("." + SYSTEM_HOST_SUFFIX)


def google_api_for_host(host: str) -> str | None:
    """Catalog name of the Google API served on ``host`` (``{region}`` placeholder kept), if known."""
    return next((name for name, api in GOOGLE_APIS.items() if api.host == host), None)


def google_api_baseline(policy: dict[str, Any]) -> list[str]:
    """``policy.agent_gateway.google_apis.baseline``: the Google APIs every agent runtime may reach."""
    return list((((policy.get("agent_gateway") or {}).get("google_apis") or {}).get("baseline")) or [])


def google_apis_of(target: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """Every Google API an agent may reach: the policy baseline, then its own ``google_apis``."""
    return list(dict.fromkeys(google_api_baseline(policy) + list(target.get("google_apis") or [])))


def _check_google_apis(doc: dict[str, Any], where: Any) -> list[str]:
    """Google API declarations: known APIs, on agents only, and covering the agents' model hosts."""
    problems: list[str] = []
    targets, policy = doc["targets"], doc["policy"]
    known = ", ".join(sorted(GOOGLE_APIS))
    for api in google_api_baseline(policy):
        if api not in GOOGLE_APIS:
            problems.append(f"policy.agent_gateway.google_apis.baseline: unknown Google API '{api}' (known: {known})")
    reserved = {api.service_id: name for name, api in GOOGLE_APIS.items()}
    for name in sorted(targets):
        target = targets[name]
        label = where("targets", name)
        if name in reserved:
            problems.append(f"{label}: the name '{name}' is the Agent Registry entry of the Google API "
                            f"'{reserved[name]}'; pick another target name")
        declared = list(target.get("google_apis") or [])
        if declared and target["kind"] not in WORKLOAD_KINDS:
            problems.append(f"{label}: google_apis is only for agents (kinds {', '.join(sorted(WORKLOAD_KINDS))}): "
                            "they are the workloads that call Google APIs through the Agent Gateway")
        for api in declared:
            if api not in GOOGLE_APIS:
                problems.append(f"{label}: unknown Google API '{api}' in google_apis (known: {known})")
        if target["kind"] == "model" and not target.get("example") and _is_system_endpoint(target):
            host = endpoint_host(target["deploy"]["endpoint"])
            if not google_api_for_host(host):
                hosts = ", ".join(sorted(api.host for api in GOOGLE_APIS.values()))
                problems.append(f"{label}: deploy.endpoint host '{host}' is not a known Google API host ({hosts})")
    for name in sorted(targets):
        target = targets[name]
        if target.get("example") or target["kind"] not in WORKLOAD_KINDS:
            continue
        reachable = set(google_apis_of(target, policy))
        for model in target.get("models") or []:
            model_target = targets.get(model)
            if not model_target or model_target.get("example") or not _is_system_endpoint(model_target):
                continue
            api = google_api_for_host(endpoint_host(model_target["deploy"]["endpoint"]))
            if api and api not in reachable:
                problems.append(f"{where('targets', name)}: calls model '{model}' on the Google API '{api}' but "
                                f"doesn't declare it: add '{api}' to its google_apis (the Agent Gateway only lets "
                                "an agent reach the Google APIs it declares)")
    return problems


def _is_external(target: dict[str, Any]) -> bool:
    """A non-example ``managed: false`` target that gets its own Agent Registry entry and caller list.

    Adopted runtime entries (``deploy.registry`` pin, ``runtime`` reported) are not external targets:
    see :func:`_is_adopted`. A pinned entry without a runtime (a manual registration, a CMDB
    endpoint) stays an external target.
    """
    return (
        not target.get("example")
        and target["deploy"].get("managed") is False
        and not _is_adopted(target)
        and target["kind"] in EXTERNAL_REGISTRY
        and not _is_system_endpoint(target)
    )


def _is_adopted(target: dict[str, Any]) -> bool:
    """A non-example ``managed: false`` target adopting a runtime's registry entry: a
    ``deploy.registry`` pin whose source reports the runtime (``runtime``) it runs on."""
    return (
        not target.get("example")
        and target["deploy"].get("managed") is False
        and bool(target["deploy"].get("registry"))
        and bool(target.get("runtime"))
    )


def _is_adopted_agent(target: dict[str, Any]) -> bool:
    """An adopted target that compiles: an agent on a runtime adoption supports (Agent Runtime)."""
    return _is_adopted(target) and target.get("runtime") in ADOPTABLE_RUNTIMES


def engine_resource(runtime_resource: str) -> dict[str, str]:
    """``{project, location, engine}`` of an Agent Runtime engine resource in snapshot form
    (``//aiplatform.googleapis.com/projects/{project_number:<alias>}/locations/<loc>/reasoningEngines/<id>``)."""
    match = _ENGINE_RESOURCE.match(runtime_resource or "")
    if not match:
        raise CatalogError(f"runtime_resource '{runtime_resource}' is not an Agent Runtime engine of a layer-1 project "
                           "(//aiplatform.googleapis.com/projects/{project_number:<alias>}/locations/<location>/"
                           "reasoningEngines/<id>)")
    return match.groupdict()


def runtime_principal(runtime: str | None, runtime_resource: str) -> str:
    """The principal a runtime resource calls out as: a pure function of ``runtime_resource``.

    Agent Runtime: the engine's Agent Identity,
    ``principal://{trust_domain:<alias>}/resources/aiplatform/projects/{project_number:<alias>}/locations/<loc>/reasoningEngines/<id>``.
    The placeholders stay for the iap-egress unit to resolve (the project's Agent Identity trust
    domain, organization- or project-scoped, and its number). Other runtimes are not supported yet.
    """
    if runtime not in ADOPTABLE_RUNTIMES:
        raise CatalogError(f"runtime '{runtime}' is not supported for adoption yet (supported: "
                           f"{', '.join(sorted(ADOPTABLE_RUNTIMES))})")
    parts = engine_resource(runtime_resource)
    return (f"principal://{{trust_domain:{parts['project']}}}/resources/aiplatform/projects/"
            f"{{project_number:{parts['project']}}}/locations/{parts['location']}/reasoningEngines/{parts['engine']}")


def engine_urls(runtime_resource: str) -> list[str]:
    """The URLs an Agent Runtime engine is called on (Vertex AI REST), derived from its resource:
    for each API version, the engine's sub-resources (trailing ``/``) and its ``:query`` /
    ``:streamQuery`` methods. Placeholders stay for the iap-egress unit to substitute."""
    parts = engine_resource(runtime_resource)
    host = f"https://{parts['location']}-aiplatform.googleapis.com"
    base = f"projects/{{project_number:{parts['project']}}}/locations/{parts['location']}/reasoningEngines/{parts['engine']}"
    return [f"{host}/{version}/{base}{suffix}" for version in ENGINE_API_VERSIONS for suffix in ENGINE_URL_SUFFIXES]


def _registry_group(target: dict[str, Any]) -> str | None:
    """The iap_egress group of a target with its own Agent Registry entry (``None``: no entry)."""
    if _is_compiled(target):
        return IAP_GROUPS.get(target["kind"])
    if _is_external(target):
        return REGISTRY_GROUPS[EXTERNAL_REGISTRY[target["kind"]][0]]
    if _is_adopted_agent(target):
        return "agents"
    return None


def registry_description(text: str, callers: list[str], *, baseline: bool = False) -> str:
    """Description of an Agent Registry entry: why it exists (``text``), then who uses it.

    ``callers`` are the catalog callers of a target, or the agents that declare a Google API;
    ``baseline`` marks a Google API every agent runtime may reach (``policy.agent_gateway.google_apis
    .baseline``). Raises :class:`CatalogError` when the result exceeds the registry limit.
    """
    text = " ".join(text.split())
    if text and text[-1] not in ".!?":
        text += "."
    label = "Used by every agent (baseline)" if baseline else "Used by"
    if callers:
        used_by = f"{label}: {', '.join(callers)}."
    else:
        used_by = f"{label}." if baseline else f"{label}: no caller declared."
    out = f"{text} {used_by}".strip()
    if len(out) > REGISTRY_DESCRIPTION_MAX:
        raise CatalogError(f"Agent Registry description is {len(out)} characters, over the {REGISTRY_DESCRIPTION_MAX} "
                           f"limit: {out[:80]}...")
    return out


def _has_registry_entry(target: dict[str, Any]) -> bool:
    """A target Esmeralda registers or routes as an Agent Registry entry (deployed, external or adopted)."""
    return _is_compiled(target) or _is_external(target) or _is_adopted_agent(target)


def _check_descriptions(doc: dict[str, Any], where: Any) -> list[str]:
    """Targets with an Agent Registry entry say why they exist (the entry's description)."""
    problems: list[str] = []
    for name in sorted(doc["targets"]):
        target = doc["targets"][name]
        if not _has_registry_entry(target):
            continue
        text = " ".join(str(target.get("description") or "").split())
        if not text:
            problems.append(f"{where('targets', name)}: description is required: it becomes the description of the "
                            "target's Agent Registry entry (why it exists; the callers are added)")
        elif len(text) > TARGET_DESCRIPTION_MAX:
            problems.append(f"{where('targets', name)}: description is {len(text)} characters (max "
                            f"{TARGET_DESCRIPTION_MAX}, so the Agent Registry entry stays within its limit)")
    return problems


def _external_problems(label: str, name: str, target: dict[str, Any]) -> list[str]:
    """Endpoint shape of a non-example ``managed: false`` target (placeholders, ``{domain}`` hosts)."""
    endpoint = target["deploy"]["endpoint"]
    if target["kind"] == "adk":
        return [f"{label}: kind adk means an agent deployed on Agent Runtime (deploy.unit); declare an agent "
                "running elsewhere as kind a2a with managed: false"]
    problems = []
    unknown = sorted({p for p in _PLACEHOLDER.findall(endpoint) if p not in ENDPOINT_PLACEHOLDERS})
    if unknown:
        problems.append(f"{label}: unknown endpoint placeholder(s) {', '.join('{' + p + '}' for p in unknown)} "
                        f"(known: {', '.join('{' + p + '}' for p in sorted(ENDPOINT_PLACEHOLDERS))})")
    host = endpoint_host(endpoint)
    if not host:
        problems.append(f"{label}: deploy.endpoint '{endpoint}' is not https://<host>[:port][/path]")
        return problems
    if not re.fullmatch(r"[a-z0-9.{}-]+", host):
        problems.append(f"{label}: deploy.endpoint host '{host}' must be an exact hostname (letters, digits, dots, "
                        "hyphens, placeholders): the Agent Registry matches exact hostnames, no wildcards")
    if "{domain}" in host and not re.fullmatch(r"[a-z0-9-]+\.\{domain\}", host):
        problems.append(f"{label}: deploy.endpoint host '{host}' must be one label under {{domain}} "
                        "(<label>.{domain}: the entry point certificate covers *.{domain} only)")
    return problems


def caller_team(resolved_doc: dict[str, Any], caller: str) -> str | None:
    if caller in resolved_doc["callers"]:
        return resolved_doc["callers"][caller]["team"]
    if caller in resolved_doc["targets"]:
        return resolved_doc["targets"][caller]["owner_team"]
    return None


def _iap_ref_problems(label: str, caller: str, doc: dict[str, Any]) -> list[str]:
    """A gateway-listed caller's service-account ref must come from a unit the iap-egress unit reads."""
    if caller in doc["callers"]:
        entry = doc["callers"][caller]
        if entry.get("example") or entry.get("agent_gateway") is False:
            return []
        identity = entry["identity"]
    elif caller in doc["targets"]:
        identity = doc["targets"][caller].get("identity") or {}
    else:
        return []
    ref = identity.get("ref") if identity.get("type") == "service_account" else None
    if ref and ref.split(":", 1)[0] not in IAP_REF_SOURCES:
        return [f"{label}: caller '{caller}' would go on the Agent Gateway list as '{ref}', but the iap-egress "
                f"unit only maps {', '.join(sorted(IAP_REF_SOURCES))} refs (and agent principals); set "
                "'agent_gateway: false' on a caller that doesn't call through the Agent Gateway"]
    return []


def _check_references(doc: dict[str, Any], origins: dict[tuple[str, str], str]) -> list[str]:
    problems: list[str] = []
    teams, callers, targets, policy = doc["teams"], doc["callers"], doc["targets"], doc["policy"]
    dimensions = set((policy.get("dimensions") or {}).keys())

    def where(section: str, name: str) -> str:
        origin = origins.get((section, name))
        return f"{section[:-1]} '{name}'" + (f" ({origin})" if origin else "")

    for name in sorted(set(callers) & set(targets)):
        problems.append(f"duplicate name '{name}': declared both as a caller ({origins.get(('callers', name))}) "
                        f"and as a target ({origins.get(('targets', name))})")

    for name, profile in doc.get("profiles", {}).items():
        if name not in teams:
            problems.append(f"{where('profiles', name)}: unknown team '{name}' (register it in catalog/teams.yaml)")

    project_owner: dict[str, str] = {}
    for name in sorted(teams):
        for alias in teams[name].get("projects") or []:
            if alias in project_owner:
                problems.append(f"{where('teams', name)}: project '{alias}' is also a project of team "
                                f"'{project_owner[alias]}' (one team per project, for infra-cost attribution)")
            project_owner.setdefault(alias, name)

    for name, caller in callers.items():
        if caller["team"] not in teams:
            problems.append(f"{where('callers', name)}: unknown team '{caller['team']}'")

    units: dict[str, str] = {}
    for name, target in targets.items():
        label = where("targets", name)
        if target["owner_team"] not in teams:
            problems.append(f"{label}: unknown owner_team '{target['owner_team']}'")

        unit = target["deploy"].get("unit")
        if unit:
            if unit in units:
                problems.append(f"{label}: duplicate deploy.unit '{unit}' (also used by target '{units[unit]}')")
            units[unit] = name
            if unit.rsplit("/", 1)[-1] != name:
                problems.append(f"{label}: deploy.unit '{unit}' must end with the target name (units key the catalog "
                                "by their directory name)")
        if _is_compiled(target):
            serving = target.get("serving") or {}
            for key in ("token", "probe"):
                if key not in serving:
                    problems.append(f"{label}: serving.{key} is required for a deployed {target['kind']} target")
            expected = EXPECTED_TOKEN[target["kind"]]
            if serving.get("token") and serving["token"] != expected:
                problems.append(f"{label}: serving.token must be '{expected}' for kind {target['kind']}")

        for caller, grant in (target.get("callers") or {}).items():
            if caller == name:
                problems.append(f"{label}: lists itself as a caller")
                continue
            if _registry_group(target):
                problems += _iap_ref_problems(label, caller, doc)
            if caller in targets:
                if targets[caller]["kind"] not in WORKLOAD_KINDS:
                    problems.append(f"{label}: caller '{caller}' is a {targets[caller]['kind']} target, which has no "
                                    "workload identity to call with")
                    continue
            elif caller not in callers:
                problems.append(f"{label}: unknown caller '{caller}' (declare it under callers, or as an agent target)")
                continue
            team = caller_team(doc, caller)
            allowed = set((teams.get(team) or {}).get("cost_centers") or [])
            for cc in (grant or {}).get("cost_centers") or []:
                if cc not in allowed:
                    problems.append(f"{label}: caller '{caller}' may not bill cost centre '{cc}' (not a cost centre "
                                    f"of its team '{team}')")

        model_targets = {n for n, t in targets.items() if t["kind"] == "model"}
        if target["kind"] != "model":
            for model in target.get("models") or []:
                if model not in model_targets:
                    problems.append(f"{label}: unknown model '{model}' (declare it as a kind: model target)")

        for dim in (target.get("observability") or {}).get("dimensions") or []:
            if dim not in dimensions:
                problems.append(f"{label}: unknown dimension '{dim}' (register it under policy.dimensions)")

    for dim in ((policy.get("defaults") or {}).get("observability") or {}).get("dimensions") or []:
        if dim not in dimensions:
            problems.append(f"policy.defaults.observability: unknown dimension '{dim}'")
    return (problems + _check_external_hosts(doc, where) + _check_google_apis(doc, where)
            + _check_descriptions(doc, where) + _check_adoption(doc, where))


def _check_adoption(doc: dict[str, Any], where: Any) -> list[str]:
    """Adopted registry entries: a supported runtime with an engine resource, and no grant Esmeralda
    can't make whole.

    * Only Agent Runtime entries compile for now; adopting a ``cloud_run`` / ``gke`` entry fails, so
      nothing is granted silently. (A pinned entry without a runtime stays an external target.)
    * An adopted agent that is a caller may call targets the Agent Gateway alone enforces (external
      and adopted targets); a deployed target would also need IAM grants (``run.invoker``,
      ``aiplatform.user``) and its in-process allowlist, which adopted agents don't get yet.
    """
    problems: list[str] = []
    targets = doc["targets"]
    for name in sorted(targets):
        target = targets[name]
        if not _is_adopted(target):
            continue
        label = where("targets", name)
        pin = target["deploy"]["registry"]
        runtime = target.get("runtime")
        if runtime not in ADOPTABLE_RUNTIMES:
            shown = f"runtime '{runtime}'" if runtime else "no runtime"
            problems.append(f"{label}: adopts '{pin['id']}' from '{pin['source']}', which reports {shown}: only "
                            f"{', '.join(sorted(ADOPTABLE_RUNTIMES))} entries are supported for adoption yet (Cloud "
                            "Run and GKE adoption are planned); nothing is granted, remove the pin or mark the "
                            "target example")
            continue
        if target["kind"] != "a2a":
            problems.append(f"{label}: an adopted {runtime} entry is an agent (kind a2a), not kind {target['kind']}")
        try:
            engine_resource(target.get("runtime_resource") or "")
        except CatalogError as exc:
            problems += [f"{label}: {p}" for p in exc.problems]
    for name in sorted(targets):
        target = targets[name]
        if target.get("example") or not _is_compiled(target):
            continue
        for caller in target.get("callers") or {}:
            if caller in targets and _is_adopted(targets[caller]):
                problems.append(f"{where('targets', name)}: caller '{caller}' is an adopted agent; it may call "
                                "external and adopted targets (Agent Gateway policy only), not a deployed target, "
                                "whose IAM grants and caller allowlist Esmeralda doesn't compile for adopted agents yet")
    return problems


def _check_external_hosts(doc: dict[str, Any], where: Any) -> list[str]:
    """External endpoints: valid shape, one target per host, no clash with an entry point host."""
    problems: list[str] = []
    targets = doc["targets"]
    served = {f"{name}.{{domain}}": name for name, t in targets.items() if _is_compiled(t)}
    hosts: dict[str, str] = {}
    for name in sorted(targets):
        target = targets[name]
        if target.get("example") or target["deploy"].get("managed") is not False or _is_adopted(target):
            continue
        label = where("targets", name)
        if "endpoint" not in target["deploy"]:
            problems.append(f"{label}: deploy.endpoint is required (the pinned source reports no https interface "
                            "to fill it); set it in the catalog file")
            continue
        found = _external_problems(label, name, target)
        problems += found
        if found or not _is_external(target):
            continue
        host = endpoint_host(target["deploy"]["endpoint"])
        if host in hosts:
            problems.append(f"{label}: endpoint host '{host}' is also the host of target '{hosts[host]}' (one "
                            "Agent Registry entry, so one caller list, per host)")
        hosts.setdefault(host, name)
        if host in served:
            problems.append(f"{label}: endpoint host '{host}' is the entry point host of deployed target "
                            f"'{served[host]}'")
    return problems


def attribution_policy(policy: dict[str, Any]) -> dict[str, Any]:
    """``policy.attribution`` with its defaults: fail closed (deny / reject), flag only in dev."""
    attribution = policy.get("attribution") or {}
    return {
        "unmapped_caller": attribution.get("unmapped_caller", "deny"),
        "declared_mismatch": attribution.get("declared_mismatch", "reject"),
        "label_mismatch": attribution.get("label_mismatch", "fail"),
        "flag_environments": list(attribution.get("flag_environments", DEFAULT_FLAG_ENVIRONMENTS)),
    }


def _check_attribution(doc: dict[str, Any], env: str) -> list[str]:
    attribution = attribution_policy(doc["policy"])
    allowed = ", ".join(attribution["flag_environments"]) or "(none)"
    problems = []
    if attribution["unmapped_caller"] == "flag" and env not in attribution["flag_environments"]:
        problems.append(f"policy.attribution.unmapped_caller: 'flag' is not allowed in environment '{env}' (only in: "
                        f"{allowed}); unknown callers must be denied there")
    if attribution["label_mismatch"] == "warn" and env not in attribution["flag_environments"]:
        problems.append(f"policy.attribution.label_mismatch: 'warn' is not allowed in environment '{env}' (only in: "
                        f"{allowed}); metadata that disagrees with the catalog files must fail there")
    return problems


# ------------------------------------------------------------------------------------------
# agent factory (factory_agents, factory_projects, factory_identities)
# ------------------------------------------------------------------------------------------

# GCP service account ids: 6-30 characters, lower-case letters, digits and dashes, starting with a
# letter and not ending with a dash.
_SA_ACCOUNT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
# Prefix of the (team x agent) service account ids: fa-<team code>-<agent code>-<env>.
FACTORY_SA_PREFIX = "fa"
# Unit output maps of the factory service account emails, mapped by the iap-egress unit to the
# references factory_identity_ref() and factory_agent_ref() return.
FACTORY_IDENTITY_OUTPUT = "factory_identity_emails"  # "<team>/<agent>" -> email
FACTORY_LEGACY_OUTPUT = "factory_agent_emails"  # "<agent>" -> email (legacy per-agent accounts)


def factory_enabled(policy: dict[str, Any]) -> bool:
    """``policy.factory.enabled``: whether this environment compiles its factory agents."""
    return bool((policy.get("factory") or {}).get("enabled", False))


def factory_identity_account_id(team_short: str, agent_short: str, env: str) -> str:
    """The service account id of a team's own identity for an agent: ``fa-<team>-<agent>-<env>``."""
    return f"{FACTORY_SA_PREFIX}-{team_short}-{agent_short}-{env}"


def factory_identity_ref(team: str, agent: str) -> str:
    """``layer-3-security:factory_<team>_<agent>_sa_email`` (dashes as underscores): the reference of
    a team's service account for an agent, resolved by the iap-egress unit from the
    ``factory_identity_emails`` map output (key ``<team>/<agent>``)."""
    return f"layer-3-security:factory_{team.replace('-', '_')}_{agent.replace('-', '_')}_sa_email"


def factory_agent_ref(name: str) -> str:
    """``layer-3-security:factory_<agent>_sa_email``: the reference of an agent's legacy per-agent
    service account, resolved by the iap-egress unit from the ``factory_agent_emails`` map output."""
    return f"layer-3-security:factory_{name.replace('-', '_')}_sa_email"


def _team_factory(doc: dict[str, Any], team: str) -> dict[str, Any]:
    return ((doc.get("profiles") or {}).get(team) or {}).get("factory") or {}


def _internal_teams(teams: dict[str, Any]) -> list[str]:
    return sorted(t for t, e in teams.items() if not e.get("example") and not e.get("external"))


def _payers(doc: dict[str, Any], agent: dict[str, Any]) -> list[str]:
    return sorted(agent.get("allowed_payers") or _internal_teams(doc["teams"]))


def _factory_teams(doc: dict[str, Any]) -> list[str]:
    """Teams that run the factory: a non-example team whose profile declares factory.scion_project."""
    return [t for t in sorted(doc.get("profiles") or {})
            if _team_factory(doc, t).get("scion_project") and not (doc["teams"].get(t) or {}).get("example")]


def _check_factory_agents(doc: dict[str, Any], origins: dict[tuple[str, str], str], env: str) -> list[str]:
    """Factory agents and team projects: teams exist, unique codes and projects, every (team x agent)
    service account id valid (<= 30 characters) and unique, no name shared with a caller or target."""
    problems: list[str] = []
    teams = doc["teams"]
    agents = doc.get("factory_agents") or {}
    codes: dict[str, str] = {}
    ids: dict[str, str] = {}

    def claim(account_id: str, what: str, label: str) -> None:
        if not _SA_ACCOUNT_ID.match(account_id):
            problems.append(f"{label}: service account id '{account_id}' ({what}) is not a valid GCP account id "
                            "(6-30 characters: lower-case letters, digits, dashes); use shorter codes")
        if account_id in ids:
            problems.append(f"{label}: service account id '{account_id}' is also the id of {ids[account_id]}")
        ids.setdefault(account_id, what)

    for name in sorted(agents):
        agent = agents[name]
        origin = origins.get(("factory_agents", name))
        label = f"factory agent '{name}'" + (f" ({origin})" if origin else "")
        if agent["owner_team"] not in teams:
            problems.append(f"{label}: unknown owner_team '{agent['owner_team']}' (register it in catalog/teams.yaml)")
        for payer in agent.get("allowed_payers") or []:
            if payer not in teams:
                problems.append(f"{label}: unknown team '{payer}' in allowed_payers")
        if agent["short"] in codes:
            problems.append(f"{label}: agent code '{agent['short']}' is also the code of '{codes[agent['short']]}'")
        codes.setdefault(agent["short"], name)
        if agent.get("legacy_service_account_id"):
            claim(f"{agent['legacy_service_account_id']}-{env}", f"legacy account of {name}", label)
        if name in doc["callers"] or name in doc["targets"]:
            problems.append(f"{label}: the name '{name}' is also a catalog caller or target")
        template = ((agent.get("runtime") or {}).get("scion") or {}).get("template")
        if template and template.rsplit("/", 1)[-1] != name:
            problems.append(f"{label}: runtime.scion.template '{template}' must end with the agent name")

    projects: dict[str, str] = {}
    team_codes: dict[str, str] = {}
    for team in _factory_teams(doc):
        factory = _team_factory(doc, team)
        label = f"team '{team}' (factory)"
        project, short = factory["scion_project"], factory.get("short", "")
        if project in projects:
            problems.append(f"{label}: scion_project '{project}' is also the Scion project of team "
                            f"'{projects[project]}' (one team per project: the project is the billing boundary)")
        projects.setdefault(project, team)
        if short in team_codes:
            problems.append(f"{label}: team code '{short}' is also the code of team '{team_codes[short]}'")
        team_codes.setdefault(short, team)
        for name in sorted(agents):
            if team in _payers(doc, agents[name]):
                claim(factory_identity_account_id(short, agents[name]["short"], env), f"{team}/{name}", label)
    return problems


def _active_factory_agents(resolved: Resolved) -> list[str]:
    """Factory agents compiled in this environment: none unless policy.factory.enabled; examples aside."""
    if not factory_enabled(resolved.policy):
        return []
    return [n for n in sorted(resolved.factory_agents) if not resolved.factory_agents[n].get("example")]


def compile_factory_agents(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The ``factory_agents`` map of ``catalog/.resolved/<env>.json``: what each agent is and who owns it.

    One entry per active factory agent (:func:`_active_factory_agents`): ``owner_team`` and its
    ``cost_centers`` (reports join the agent name to them: ``factory_agent_owners``), ``short`` (agent
    code), ``quota`` (declared; the llm-gateway enforces one quota per verified caller for now),
    ``allowed_payers`` (explicit: every internal, non-example team when unset), ``description``,
    ``scion_template`` and, for the first-release agents, ``legacy_service_account_id`` (with the
    environment suffix) and its ``legacy_principal``. Empty when the factory is off.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in _active_factory_agents(resolved):
        agent = resolved.factory_agents[name]
        team = agent["owner_team"]
        entry: dict[str, Any] = {
            "owner_team": team,
            "cost_centers": list((resolved.teams.get(team) or {}).get("cost_centers") or []),
            "short": agent["short"],
            "quota": dict(agent.get("quota") or {}),
            "allowed_payers": _payers(resolved.document, agent),
            "description": " ".join(str(agent.get("description") or "").split()),
            "scion_template": ((agent.get("runtime") or {}).get("scion") or {}).get("template", ""),
        }
        if agent.get("legacy_service_account_id"):
            entry["legacy_service_account_id"] = f"{agent['legacy_service_account_id']}-{resolved.env}"
            entry["legacy_principal"] = factory_agent_ref(name)
        out[name] = entry
    return out


def compile_factory_identities(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The ``factory_identities`` map: one service account per (paying team x agent), layer 3 creates.

    Keyed ``<team>/<agent>`` for every team that runs the factory (:func:`_factory_teams`) and every
    active agent whose ``allowed_payers`` include it: ``team`` (who pays: its principal_teams row),
    ``agent`` (the llm-gateway workload name), ``owner_team`` (from the agent declaration),
    ``service_account_id`` (``fa-<team code>-<agent code>-<env>``), ``principal`` (reference) and the
    team's ``default_cost_center``. Empty when the factory is off.
    """
    agents = _active_factory_agents(resolved)
    out: dict[str, dict[str, Any]] = {}
    if not agents:
        return out
    doc = resolved.document
    for team in _factory_teams(doc):
        short = _team_factory(doc, team)["short"]
        cost_centers = list((resolved.teams.get(team) or {}).get("cost_centers") or [])
        for name in agents:
            agent = resolved.factory_agents[name]
            if team not in _payers(doc, agent):
                continue
            out[f"{team}/{name}"] = {
                "team": team,
                "agent": name,
                "owner_team": agent["owner_team"],
                "service_account_id": factory_identity_account_id(short, agent["short"], resolved.env),
                "principal": factory_identity_ref(team, name),
                "default_cost_center": cost_centers[0],
            }
    return out


def compile_factory_projects(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The ``factory_projects`` map of ``catalog/.resolved/<env>.json``: the teams' Scion projects.

    One Scion project per team is the billing boundary of factory runs: a run started in a team's
    project (``profiles.<team>.factory.scion_project``) is billed to that team, its agents running as
    the team's own service accounts. Entry, keyed by project slug: ``team``, its ``cost_centers``,
    ``default_cost_center`` (the first) and ``agents`` (agent -> service account id of the team's
    identity for it). Empty when the factory is off. ``esmeralda factory sync`` publishes ``ESMERALDA_BILLED_TEAM``,
    the default cost centre and the agent -> service account mapping on each project; enforcement at
    the gateway is not part of this map.
    """
    identities = compile_factory_identities(resolved)
    if not factory_enabled(resolved.policy):
        return {}
    out: dict[str, dict[str, Any]] = {}
    doc = resolved.document
    for team in _factory_teams(doc):
        cost_centers = list((resolved.teams.get(team) or {}).get("cost_centers") or [])
        out[_team_factory(doc, team)["scion_project"]] = {
            "team": team,
            "cost_centers": cost_centers,
            "default_cost_center": cost_centers[0],
            "agents": {i["agent"]: i["service_account_id"] for i in identities.values() if i["team"] == team},
        }
    return out


# ------------------------------------------------------------------------------------------
# resolve
# ------------------------------------------------------------------------------------------


def catalog_dir(root: Path) -> Path:
    path = root / CATALOG_DIR
    if not (path / SOURCES_FILE).is_file():
        raise CatalogError(f"{CATALOG_DIR}/{SOURCES_FILE} not found under {root}")
    return path


def _sources_doc(root: Path, schema: dict[str, Any]) -> dict[str, Any]:
    label = f"{CATALOG_DIR}/{SOURCES_FILE}"
    doc = load_yaml(catalog_dir(root) / SOURCES_FILE, label)
    check_header(doc, label)
    problems = validate(schema, "sources_document", doc, label)
    if problems:
        raise CatalogError(problems)
    return doc


def environments(root: Path) -> list[str]:
    """Environments with a ``catalog/environments/<env>.yaml``."""
    schema = load_schema(root)
    env_dir = catalog_dir(root) / _sources_doc(root, schema).get("environments_dir", "environments")
    return sorted(p.stem for p in env_dir.glob("*.yaml"))


def _environment_doc(root: Path, schema: dict[str, Any], sources_doc: dict[str, Any], env: str) -> dict[str, Any]:
    env_dir = sources_doc.get("environments_dir", "environments")
    path = catalog_dir(root) / env_dir / f"{env}.yaml"
    label = f"{CATALOG_DIR}/{env_dir}/{env}.yaml"
    if not path.is_file():
        known = ", ".join(sorted(p.stem for p in path.parent.glob("*.yaml"))) or "(none)"
        raise CatalogError(f"unknown environment '{env}': {label} not found (known: {known})")
    doc = load_yaml(path, label)
    check_header(doc, label)
    problems = validate(schema, "environment_document", doc, label)
    if doc.get("environment") != env:
        problems.append(f"{label}: environment is '{doc.get('environment')}', expected '{env}'")
    if problems:
        raise CatalogError(problems)
    return doc


def _source_entry(source: Source) -> str | dict[str, Any]:
    """A source in the resolved ``sources`` list: its name, or ``{name, type, snapshot, sha256}``
    for a snapshot source (so a changed snapshot shows up in the resolved catalog)."""
    if not isinstance(source, SnapshotSource):
        return source.name
    return {"name": source.name, "type": source.type_name, "snapshot": source.snapshot_label(),
            "sha256": source.snapshot_sha256}


def _check_optional_snapshots(loaded: list[tuple[Source, Layer]]) -> list[str]:
    """An optional source with no snapshot is fine only while no catalog file adopts one of its entries."""
    problems = []
    missing = {s.name: s for s, _ in loaded if isinstance(s, SnapshotSource) and s.snapshot_missing}
    if not missing:
        return problems
    for source, layer in loaded:
        if isinstance(source, SnapshotSource):
            continue
        for name in sorted(layer.targets):
            for pin_field, pin_source, pin_id in target_pins(layer.targets[name] or {}):
                src = missing.get(pin_source)
                if src:
                    problems.append(f"targets.{name} ({layer.origins.get(('targets', name), source.name)}) adopts "
                                    f"'{pin_id}' from '{src.name}' ({pin_field}), whose snapshot "
                                    f"{src.snapshot_label()} is missing: run "
                                    f"`{fetch_command(src.env or '<env>', src.name)}` (an optional source "
                                    "becomes mandatory once a catalog file adopts one of its entries)")
    return problems


def resolve(root: Path, env: str, *, strict_findings: bool = True) -> Resolved:
    """Merge the sources, apply the environment overrides and defaults, and validate.

    Offline by construction: external sources are read from their committed snapshots only.
    Source findings (:meth:`Source.findings`) fail the resolve under ``policy.attribution
    .label_mismatch: fail``; with ``strict_findings=False`` (``catalog diff``) they are only
    reported in :attr:`Resolved.findings`.
    """
    schema = load_schema(root)
    sources_doc = _sources_doc(root, schema)
    env_doc = _environment_doc(root, schema, sources_doc, env)
    sources = build_sources(root, catalog_dir(root), schema, sources_doc, env)

    loaded = [(source, source.load()) for source in sources]
    problems = _check_optional_snapshots(loaded)
    if problems:
        raise CatalogError(problems)
    warnings = [w for _, layer in loaded for w in layer.warnings]
    merged = merge_layers(loaded)
    acc = merged.layer
    origins = {
        (section, name): record["origin"]
        for key, record in merged.provenance.items()
        for section, _, name in [key.partition(".")]
        if "." not in name
    }

    env_label = f"environments/{env}.yaml"
    doc: dict[str, Any] = {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "environment": env,
        "sources": [_source_entry(s) for s in sources] + [env_label],
        "teams": acc.teams,
        "profiles": acc.profiles,
        "callers": acc.callers,
        "targets": acc.targets,
        "factory_agents": acc.factory_agents,
        "policy": acc.policy,
        "inventory": acc.inventory,
    }
    overrides = env_doc.get("overrides") or {}
    sections = ("teams", "callers", "targets", "factory_agents", "policy")
    before = {section: copy.deepcopy(doc[section]) for section in sections}
    for section in sections:
        if overrides.get(section):
            doc[section] = _override(doc[section], overrides[section])
    doc["provenance"] = apply_override_provenance(
        merged.provenance, before, doc, {k: v for k, v in overrides.items() if v and k != "policy"}, env_label
    )
    _apply_defaults(doc["targets"], (doc["policy"].get("defaults") or {}))

    label = f"resolved catalog ({env})"
    problems = validate(schema, "resolved", doc, label)
    if problems:
        raise CatalogError(problems)
    problems = _check_references(doc, origins) + _check_attribution(doc, env) + _check_factory_agents(doc, origins, env)
    if problems:
        raise CatalogError(problems)
    findings = [
        {"kind": f["kind"], "source": source.name, "subject": f["subject"], "detail": f["detail"]}
        for source in sources
        for f in source.findings(doc)
    ]
    if findings and strict_findings and attribution_policy(doc["policy"])["label_mismatch"] != "warn":
        raise CatalogError([f"{f['source']}: {f['subject']}: {f['detail']}" for f in findings] + [
            "policy.attribution.label_mismatch is 'fail': fix the catalog files or the labels, or set "
            f"'warn' (only in flag_environments); `esmeralda catalog diff --env {env}` lists every finding"
        ])
    adopted = {name: src for name, src in merged.adopted.items() if name in doc["targets"]}
    adopted_by = {name: list(srcs) for name, srcs in merged.adopted_by.items() if name in doc["targets"]}
    suggestions = [
        {"kind": f["kind"], "source": source.name, "subject": f["subject"], "detail": f["detail"]}
        for source in sources
        for f in source.suggestions(doc)
    ]
    return Resolved(
        env=env,
        document=doc,
        origins=origins,
        adopted=adopted,
        warnings=warnings,
        gateway_warnings=_envoy_warnings_for_env(root, env, doc["targets"]),
        findings=findings,
        adopted_by=adopted_by,
        suggestions=suggestions,
    )


def envoy_agent_host_warnings(targets: Mapping[str, Any], gateways: Mapping[str, Any]) -> list[str]:
    """Warns when any agent host routes through Envoy, which loses per-caller checks for non-agent callers."""
    enabled = gateways.get("enabled") or []
    if "envoy" not in enabled:
        return []
    host_rules = gateways.get("host_rules") or {}
    default = gateways.get("default")
    routed: list[str] = []
    for name, entry in sorted(targets.items()):
        if not isinstance(entry, Mapping):
            continue
        if entry.get("kind") not in ("a2a", "adk"):
            continue
        if host_rules.get(name, default) == "envoy":
            routed.append(name)
    if not routed:
        return []
    hosts = ", ".join(routed)
    return [
        f"Agent host(s) routed through Envoy ({hosts}): Agent Runtime accepts only access tokens and never "
        "receives the caller's credential, so Envoy calls with its own service account and non-agent callers "
        "lose per-caller checks at the agent. Keep agent hosts on `direct` unless you accept that limitation."
    ]


def _envoy_warnings_for_env(root: Path, env: str, targets: Mapping[str, Any]) -> list[str]:
    from esmeralda.ops import repo

    try:
        gw = repo.gateways_block(root, env)
    except (repo.OpsError, OSError):
        return []
    return envoy_agent_host_warnings(targets, gw)


# ------------------------------------------------------------------------------------------
# compile (Terraform) and the committed resolved file
# ------------------------------------------------------------------------------------------


def _compiled_callers(resolved: Resolved, target: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Callers that become IAM members (agents with a unit, service-account callers), and the rest.

    Adopted agents count as compiled callers too (their principal is derived from the runtime
    resource); the resolve only lets them call targets the Agent Gateway alone enforces.
    """
    compiled, other = [], []
    for caller in target.get("callers") or {}:
        if caller in resolved.targets:
            agent = resolved.targets[caller]
            (compiled if _is_compiled(agent) or _is_adopted_agent(agent) else other).append(caller)
        elif resolved.callers[caller]["identity"]["type"] == "service_account":
            compiled.append(caller)
        else:
            other.append(caller)
    return compiled, other


def compile_terraform(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The ``catalog`` map the layer-5 units read from env.yaml: one entry per deployed target.

    Entry shape (unchanged from the former inline env.yaml map): ``kind``, ``unit``, ``token``,
    ``probe``, optional ``timeout`` and optional ``callers`` (names whose service accounts the
    units grant ``run.invoker`` / ``aiplatform.user``), plus ``description``: the description of the
    target's Agent Registry entry (its catalog description, then "Used by: <every catalog caller>").
    Example entries, ``managed: false`` targets and models are not part of it.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(resolved.targets):
        target = resolved.targets[name]
        if not _is_compiled(target):
            continue
        serving = target["serving"]
        entry: dict[str, Any] = {
            "kind": target["kind"],
            "unit": target["deploy"]["unit"],
            "token": serving["token"],
            "probe": serving["probe"],
            "description": registry_description(target.get("description") or "", list(target.get("callers") or {})),
        }
        if "timeout" in serving:
            entry["timeout"] = serving["timeout"]
        callers, _ = _compiled_callers(resolved, target)
        if callers:
            entry["callers"] = callers
        out[name] = entry
    return out


def _identity_member(identity: dict[str, Any] | None) -> str | None:
    """A service-account identity as an IAP member: its ``<unit>:<output>`` ref, or its literal id."""
    if not identity or identity.get("type") != "service_account":
        return None
    return identity.get("ref") or identity.get("id")


def _agent_members(name: str, agent: dict[str, Any]) -> list[str]:
    """An agent caller on an Agent Gateway list: its Agent Identity principal, then its service account.

    An adopted agent has no unit: its principal is the ``adopted/<name>:agent_identity_principal``
    reference, derived from its runtime resource by the iap-egress unit (``adopted_targets``).
    """
    if _is_adopted_agent(agent):
        return [ADOPTED_REF.format(name=name)]
    members = [f"{agent['deploy']['unit']}:{WORKLOAD_PRINCIPAL_OUTPUT}"]
    member = _identity_member(agent.get("identity"))
    if member:
        members.append(member)
    return members


def _gateway_agents(resolved: Resolved) -> list[str]:
    """Deployed agents (Agent Runtime units): the workloads that egress through the Agent Gateway."""
    return [n for n in sorted(resolved.targets)
            if resolved.targets[n]["kind"] in WORKLOAD_KINDS and _is_compiled(resolved.targets[n])]


def compile_google_apis(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The Google API entries of the Agent Registry (``google_apis``), registered by layer 4.

    One entry per Google API that at least one deployed agent may reach, keyed by its registry
    ``service_id`` (``{region}`` kept for layer 4 to substitute): ``api`` (catalog name), ``url``
    (``https://<host>``; layer 4 also registers ``<url>:443``), ``protocol_binding``,
    ``display_name``, ``description`` (the API's known-hosts description, then the agents that may
    reach it), ``grant`` and ``callers`` (the agents that may reach it). ``grant`` says who
    writes the entry's ``roles/iap.egressor`` policy:

    * ``baseline`` (``policy.agent_gateway.google_apis.baseline``): layer 4, for the agent projects,
      so a replaced engine can start (sessions, telemetry) before its new identity is granted;
    * ``callers`` (an agent's own ``google_apis``): the ``iap-egress`` unit, for each declaring
      agent's Agent Identity (listed in ``iap_egress.endpoints`` under the same key).

    No deployed agent, no entry: an API nobody declares is not registered, so the gateway denies it.
    """
    agents = _gateway_agents(resolved)
    if not agents:
        return {}
    baseline = google_api_baseline(resolved.policy)
    callers: dict[str, list[str]] = {api: list(agents) for api in baseline}
    for name in agents:
        for api in resolved.targets[name].get("google_apis") or []:
            if api not in baseline:
                callers.setdefault(api, []).append(name)
    out: dict[str, dict[str, Any]] = {}
    for api_name in sorted(callers):
        api = GOOGLE_APIS[api_name]
        out[api.service_id] = {
            "api": api_name,
            "url": f"https://{api.host}",
            "protocol_binding": api.protocol_binding,
            "display_name": api.display_name,
            "description": registry_description(api.description, callers[api_name], baseline=api_name in baseline),
            "grant": "baseline" if api_name in baseline else "callers",
            "callers": callers[api_name],
        }
    return out


def compile_iap_egress(resolved: Resolved) -> dict[str, dict[str, list[str]]]:
    """The Agent Gateway per-target ``roles/iap.egressor`` member lists, derived from target callers.

    Shape: ``{"agents": {...}, "endpoints": {...}, "mcp_servers": {...}}`` (the
    ``IAP_TARGET_POLICIES_JSON`` layout of ``grant_iap_egress.sh``): deployed ``a2a`` / ``mcp``
    targets, and non-example ``managed: false`` targets by their Agent Registry entry type (``http``
    and non-Google ``model`` endpoints under ``endpoints``, ``mcp`` under ``mcp_servers``, ``a2a``
    under ``agents``). Every such target is listed, with an empty list when no caller is enforced:
    the script then writes an empty policy (nobody), never skips the entry. ``endpoints`` also
    lists the Google API entries agents declare in their own ``google_apis`` (``grant: callers`` in
    :func:`compile_google_apis`, keyed by registry service id) with the declaring agents; layer 4
    grants the baseline Google APIs. Members are unresolved references the ``iap-egress`` unit maps
    to unit outputs: ``<unit>:agent_identity_principal``
    (an agent caller's Agent Identity principal) and ``<unit>:<output>`` service-account refs
    (``layer-3-security:<x>_sa_email``); a literal service-account id passes through unchanged.
    Per target, in order: each agent caller's principal then service account, the policy
    ``agent_gateway.shared_workload_identity`` when the target has an agent caller (``mcp`` / ``a2a``
    kinds it lists, never endpoints), then the other service-account callers. Callers that are not
    enforced (groups, examples, ...) are skipped, the same set ``compile_terraform`` leaves out of
    ``callers``, and so are callers marked ``agent_gateway: false``: they reach the target directly
    (an Apigee proxy runtime, say), so they keep the target's IAM grant but never hold
    ``roles/iap.egressor`` on its registry entry.
    """
    shared = (resolved.policy.get("agent_gateway") or {}).get("shared_workload_identity") or {}
    out: dict[str, dict[str, list[str]]] = {group: {} for group in IAP_EGRESS_GROUPS}
    for name in sorted(resolved.targets):
        target = resolved.targets[name]
        group = _registry_group(target)
        if not group:
            continue
        callers, _ = _compiled_callers(resolved, target)
        workload: list[str] = []
        adopted: list[str] = []
        others: list[str] = []
        for caller in callers:
            if caller in resolved.targets:
                agent = resolved.targets[caller]
                (adopted if _is_adopted_agent(agent) else workload).extend(_agent_members(caller, agent))
            else:
                if resolved.callers[caller].get("agent_gateway") is False:
                    continue  # reaches the target directly (e.g. Apigee): IAM only, no gateway grant
                member = _identity_member(resolved.callers[caller]["identity"])
                if member:
                    others.append(member)
        members = list(workload)
        if workload and shared and group != "endpoints" and target["kind"] in shared.get("kinds", []):
            members.append(shared["ref"])
        members += adopted + others
        out[group][name] = list(dict.fromkeys(members))
    for service_id, entry in compile_google_apis(resolved).items():
        if entry["grant"] != "callers":
            continue
        members = [m for agent in entry["callers"] for m in _agent_members(agent, resolved.targets[agent])]
        out["endpoints"][service_id] = list(dict.fromkeys(members))
    return out


def compile_external_targets(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The Agent Registry entries of non-example ``managed: false`` targets (``external_targets``).

    One entry per target, keyed by target name (the entry's ``service_id``): ``kind``, ``registry``
    (``endpoint`` | ``mcp_server`` | ``agent``), ``url`` (the catalog endpoint, placeholders such as
    ``{domain}`` kept for the ``iap-egress`` unit to substitute from layer outputs),
    ``protocol_binding``, ``description`` (the catalog description, then "Used by: <callers>") and
    ``owner_team``. Targets on Google API hosts are left
    out: they are Google API entries (:func:`compile_google_apis`), registered by layer 4. Their
    caller lists are in ``iap_egress`` under the matching group.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(resolved.targets):
        target = resolved.targets[name]
        if not _is_external(target):
            continue
        registry, binding = EXTERNAL_REGISTRY[target["kind"]]
        out[name] = {
            "kind": target["kind"],
            "registry": registry,
            "url": target["deploy"]["endpoint"],
            "protocol_binding": binding,
            "description": registry_description(target.get("description") or "", list(target.get("callers") or {})),
            "owner_team": target["owner_team"],
        }
    return out


def compile_adopted_targets(resolved: Resolved) -> dict[str, dict[str, Any]]:
    """The governance Agent Registry entries of adopted Agent Runtime agents (``adopted_targets``).

    The Agent Gateway reads only the governance registry, while a runtime registers an engine in its
    own project's registry, which the gateway never consults. So an adopted engine gets an
    Esmeralda-owned agent entry in the governance registry, keyed by target name (its
    ``service_id``), whose URLs are derived from the engine resource alone (:func:`engine_urls`):
    longest-prefix matching makes them win over the host-level ``{region}-aiplatform`` Google API
    entry for that engine. Its caller list is ``iap_egress.agents[<name>]``. Entry: ``registry``
    (``agent``), ``registry_id`` and ``source`` (the pin), ``runtime``, ``runtime_resource``,
    ``project`` (layer-1 alias), ``location``, ``engine``, ``urls``, ``protocol_binding``,
    ``description`` (catalog description, the adopted entry, then "Used by"), ``owner_team`` and
    ``principal`` (:func:`runtime_principal`, the agent's identity when it is a caller). Placeholders
    stay for the iap-egress unit. Discovered entries, example targets and other runtimes are left out.
    """
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(resolved.targets):
        target = resolved.targets[name]
        if not _is_adopted_agent(target):
            continue
        pin = target["deploy"]["registry"]
        parts = engine_resource(target["runtime_resource"])
        text = f"{target.get('description') or ''} Adopted from {pin['source']} entry {pin['id']}."
        out[name] = {
            "registry": "agent",
            "registry_id": pin["id"],
            "source": pin["source"],
            "runtime": target["runtime"],
            "runtime_resource": target["runtime_resource"],
            "project": parts["project"],
            "location": parts["location"],
            "engine": parts["engine"],
            "urls": engine_urls(target["runtime_resource"]),
            "protocol_binding": "HTTP_JSON",
            "description": registry_description(text, list(target.get("callers") or {})),
            "owner_team": target["owner_team"],
            "principal": runtime_principal(target["runtime"], target["runtime_resource"]),
        }
    return out


# ------------------------------------------------------------------------------------------
# verified attribution (principal -> caller -> team)
# ------------------------------------------------------------------------------------------


def _principal(identity: dict[str, Any] | None) -> tuple[str, str] | None:
    """``(principal, principal_type)`` of a catalog identity, in the form ``caller.principal`` takes.

    Service accounts and SPIFFE identities stay unresolved references (``<unit>:<output>``) when
    they have one; the unit that writes the table maps them to values. Groups read
    ``group:<email>``, federated identities ``<issuer>#<subject>`` (two issuers may share a subject).
    """
    if not identity:
        return None
    kind = identity.get("type")
    if kind in ("service_account", "spiffe"):
        value = identity.get("ref") or identity.get("id")
    elif kind == "group":
        value = f"group:{identity['id']}"
    elif kind == "apigee_app":
        value = identity["id"]
    elif kind == "federated":
        value = f"{identity['issuer']}#{identity['subject']}"
    else:
        return None
    return (value, PRINCIPAL_TYPE[kind]) if value else None


def _workload_principals(target: dict[str, Any]) -> list[tuple[str, str]]:
    """An agent's verified identities: its Agent Identity principal, then the identity it calls out as."""
    out = [(f"{target['deploy']['unit']}:{WORKLOAD_PRINCIPAL_OUTPUT}", AGENT_PRINCIPAL_TYPE)]
    own = _principal(target.get("identity"))
    if own:
        out.append(own)
    return out


def _shared_identity(resolved: Resolved) -> dict[str, Any]:
    return (resolved.policy.get("agent_gateway") or {}).get("shared_workload_identity") or {}


def _referenced_callers(resolved: Resolved) -> set[str]:
    """Callers some target of this environment lists (examples aside)."""
    return {
        caller
        for target in resolved.targets.values()
        if not target.get("example")
        for caller in (target.get("callers") or {})
    }


def compile_principal_teams(resolved: Resolved) -> list[dict[str, Any]]:
    """Rows of the ``principal_teams`` attribution table: every verified principal of the environment.

    One row per principal: ``principal`` (a ``<unit>:<output>`` reference, a literal id,
    ``group:<email>`` or ``<issuer>#<subject>``), ``principal_type`` (``agent_runtime``,
    ``service_account``, ``spiffe``, ``group``, ``apigee_app``, ``oidc``), ``caller`` (catalog caller
    or agent target), ``team`` and the team's ``cost_centers``. Deployed agents contribute their
    Agent Identity principal and the service account they call out as; an adopted agent that a
    target lists as a caller contributes its derived principal (``adopted/<name>:agent_identity_principal``).
    Callers contribute their
    identity when a target of the environment lists them, or when the identity is not a unit output
    (groups, literal ids): a unit-output identity no target uses may not exist in the environment.
    Example entries are left out, and so is the policy's shared workload identity: several agents
    present it, so it can't name one team (the fix is per-agent outbound identity, #134). A
    principal mapped to two different teams is an error.
    """
    shared = _shared_identity(resolved).get("ref")
    referenced = _referenced_callers(resolved)
    rows: dict[str, dict[str, Any]] = {}
    problems: list[str] = []

    def add(principal: str, principal_type: str, caller: str, team: str) -> None:
        if principal == shared:
            return
        row = {
            "principal": principal,
            "principal_type": principal_type,
            "caller": caller,
            "team": team,
            "cost_centers": list((resolved.teams.get(team) or {}).get("cost_centers") or []),
        }
        existing = rows.get(principal)
        if existing and existing["team"] != team:
            problems.append(f"principal '{principal}' maps to team '{existing['team']}' (caller "
                            f"'{existing['caller']}') and to team '{team}' (caller '{caller}')")
        rows.setdefault(principal, row)

    for name in sorted(resolved.targets):
        target = resolved.targets[name]
        if target["kind"] in WORKLOAD_KINDS and _is_compiled(target):
            for principal, principal_type in _workload_principals(target):
                add(principal, principal_type, name, target["owner_team"])
        elif _is_adopted_agent(target) and name in referenced:
            # An adopted agent that is a caller: its principal derived from the runtime resource.
            add(ADOPTED_REF.format(name=name), AGENT_PRINCIPAL_TYPE, name, target["owner_team"])
    for name in sorted(resolved.callers):
        entry = resolved.callers[name]
        if entry.get("example"):
            continue
        if entry["identity"].get("ref") and name not in referenced:
            continue
        found = _principal(entry["identity"])
        if found:
            add(found[0], found[1], name, entry["team"])
    # Agent factory (policy.factory.enabled): each (team x agent) service account under the team that
    # pays (its Scion project's team); the legacy per-agent accounts under the agent's owner team.
    for identity in compile_factory_identities(resolved).values():
        add(identity["principal"], PRINCIPAL_TYPE["service_account"], identity["agent"], identity["team"])
    for name, agent in compile_factory_agents(resolved).items():
        if agent.get("legacy_principal"):
            add(agent["legacy_principal"], PRINCIPAL_TYPE["service_account"], name, agent["owner_team"])
    if problems:
        raise CatalogError(problems)
    return [rows[p] for p in sorted(rows)]


def compile_caller_allowlists(resolved: Resolved) -> dict[str, list[dict[str, Any]]]:
    """Per guarded target (deployed ``mcp`` / ``a2a``), the principals the in-process guard accepts.

    Entries: ``principal``, ``caller``, ``team`` and ``cost_centers`` (the cost centres the caller
    may declare on this target: its grant's, else its team's). The callers are the same set that
    gets the target's IAM grant (agents with a unit, service-account callers, including those
    marked ``agent_gateway: false``). When agents call out as the policy's shared workload identity
    (targets of ``shared_workload_identity.kinds`` with an agent caller), that identity is accepted
    too, flagged ``shared``: its team is the agents' team when they all belong to one team, else
    ``null`` (the call is verified but the gateway record decides who pays).
    """
    shared = _shared_identity(resolved)
    out: dict[str, list[dict[str, Any]]] = {}
    for name in sorted(resolved.targets):
        target = resolved.targets[name]
        if not _is_compiled(target) or target["kind"] not in GUARDED_KINDS:
            continue
        compiled, _ = _compiled_callers(resolved, target)
        grants = target.get("callers") or {}
        entries: list[dict[str, Any]] = []
        agents: list[tuple[str, str, list[str]]] = []
        for caller in compiled:
            team = caller_team(resolved.document, caller)
            cost_centers = list((grants.get(caller) or {}).get("cost_centers")
                                or (resolved.teams.get(team) or {}).get("cost_centers") or [])
            if caller in resolved.targets:
                principals = _workload_principals(resolved.targets[caller])
                agents.append((caller, team, cost_centers))
            else:
                found = _principal(resolved.callers[caller]["identity"])
                principals = [found] if found else []
            for principal, _ in principals:
                entries.append({"principal": principal, "caller": caller, "team": team, "cost_centers": cost_centers})
        if agents and shared and target["kind"] in shared.get("kinds", []):
            teams = {team for _, team, _ in agents}
            single = next(iter(teams)) if len(teams) == 1 else None
            entries.append({
                "principal": shared["ref"],
                "caller": "+".join(caller for caller, _, _ in agents),
                "team": single,
                "cost_centers": sorted({cc for _, _, ccs in agents for cc in ccs}) if single else [],
                "shared": True,
            })
        seen: set[str] = set()
        out[name] = [e for e in entries if not (e["principal"] in seen or seen.add(e["principal"]))]
    return out


def compile_attribution(resolved: Resolved) -> dict[str, Any]:
    """The ``attribution`` block of ``catalog/.resolved/<env>.json``.

    ``policy`` (``unmapped_caller``, ``declared_mismatch``), ``principal_teams`` (the table rows),
    ``shared_principals`` and ``allowlists`` (per guarded target), plus ``project_teams`` when teams
    list projects (:func:`compile_project_teams`). Also checks that every identity
    the catalog lets through a gateway or IAM grant can be attributed: allowed implies attributable.
    """
    policy = attribution_policy(resolved.policy)
    rows = compile_principal_teams(resolved)
    shared = _shared_identity(resolved).get("ref")
    known = {row["principal"] for row in rows} | ({shared} if shared else set())
    known_callers = {row["caller"] for row in rows}
    problems: list[str] = []
    for group, targets in compile_iap_egress(resolved).items():
        for target, members in targets.items():
            for member in members:
                if member not in known:
                    problems.append(f"iap_egress.{group}.{target}: '{member}' is allowed through the Agent Gateway "
                                    "but has no principal_teams row (it couldn't be attributed)")
    for target, entry in compile_terraform(resolved).items():
        for caller in entry.get("callers", []):
            if caller not in known_callers:
                problems.append(f"catalog.{target}: caller '{caller}' gets an IAM grant but has no principal_teams row")
    if problems:
        raise CatalogError(problems)
    out = {
        "policy": {k: policy[k] for k in ("unmapped_caller", "declared_mismatch")},
        "principal_teams": rows,
        "shared_principals": [shared] if shared else [],
        "allowlists": compile_caller_allowlists(resolved),
    }
    project_teams = compile_project_teams(resolved)
    if project_teams:  # omitted when no team lists projects, so such catalogs compile as before
        out["project_teams"] = project_teams
    return out


def compile_project_teams(resolved: Resolved) -> list[dict[str, str]]:
    """``attribution.project_teams``: one ``{project, team}`` row per project alias of
    ``teams.<team>.projects`` (declared in catalog files or filled from project labels), the key
    to attribute project-level infrastructure cost (billing export) to catalog teams."""
    return [
        {"project": alias, "team": team}
        for team in sorted(resolved.teams)
        for alias in sorted(resolved.teams[team].get("projects") or [])
    ]


def resolved_path(root: Path, env: str) -> Path:
    schema = load_schema(root)
    resolved_dir = _sources_doc(root, schema).get("resolved_dir", ".resolved")
    return catalog_dir(root) / resolved_dir / f"{env}.json"


def _external_provenance(resolved: Resolved) -> tuple[dict[str, Any], dict[str, dict[str, int]]]:
    """Provenance of the compiled entries an external source touched, and inventory counts per source.

    Both are empty for a files-only catalog, so its ``.resolved`` file doesn't change.
    """
    provenance = resolved.provenance
    fields = {key: record for key, record in provenance.items() if key.count(".") >= 2
              and key.split(".", 1)[0] in ("teams", "targets", "profiles")}
    entries = {".".join(key.split(".", 2)[:2]) for key in fields}
    out = {key: provenance[key] for key in sorted(set(fields) | (entries & set(provenance)))}
    summary: dict[str, dict[str, int]] = {}
    for name in sorted(resolved.adopted):
        for src in resolved.adopted_by.get(name) or [resolved.adopted[name]]:
            summary.setdefault(src, {"adopted": 0, "discovered": 0})["adopted"] += 1
    for name in resolved.inventory:
        src = provenance.get(f"inventory.{name}", {}).get("source", "unknown")
        summary.setdefault(src, {"adopted": 0, "discovered": 0})["discovered"] += 1
    return out, {src: summary[src] for src in sorted(summary)}


def render_resolved_file(resolved: Resolved) -> str:
    """Content of ``catalog/.resolved/<env>.json`` (deterministic, committed, read by env.yaml).

    When an external source contributed (adopted targets, discovered inventory, attribution fields),
    the file also carries ``provenance`` (of the compiled entries it touched) and
    ``inventory_summary``, so a reviewer sees which source changed an enforced value. Terraform reads
    only its own keys.
    """
    doc = {
        "generated_by": f"esmeralda catalog resolve --env {resolved.env} --write",
        "comment": "Generated from catalog/ (see catalog/README.md). Do not edit by hand.",
        "environment": resolved.env,
        "catalog": compile_terraform(resolved),
        "external_targets": compile_external_targets(resolved),
        "google_apis": compile_google_apis(resolved),
        "iap_egress": compile_iap_egress(resolved),
        "attribution": compile_attribution(resolved),
        "factory_agents": compile_factory_agents(resolved),
        "factory_identities": compile_factory_identities(resolved),
        "factory_projects": compile_factory_projects(resolved),
    }
    adopted = compile_adopted_targets(resolved)
    if adopted:  # omitted without adopted agents, so such catalogs compile byte-identically
        doc["adopted_targets"] = adopted
    provenance, summary = _external_provenance(resolved)
    if provenance or summary:
        doc["provenance"] = provenance
        doc["inventory_summary"] = summary
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def write_resolved(root: Path, env: str) -> Path:
    path = resolved_path(root, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_resolved_file(resolve(root, env)))
    return path


def check_resolved(root: Path, env: str) -> tuple[bool, str]:
    """Whether the committed resolved file matches the sources, and a message saying so."""
    path = resolved_path(root, env)
    expected = render_resolved_file(resolve(root, env))
    rel = path.relative_to(root).as_posix()
    if not path.is_file():
        return False, f"{rel} is missing: run `esmeralda catalog resolve --env {env} --write`"
    if path.read_text() != expected:
        return False, f"{rel} is out of date with catalog/: run `esmeralda catalog resolve --env {env} --write`"
    return True, f"{rel} is up to date"


def _hcl_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_hcl_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {_hcl_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"cannot render {type(value).__name__} as HCL")


def render_hcl(resolved: Resolved) -> str:
    """The compiled map as an HCL ``catalog = { ... }`` block (the former inline env.yaml form)."""
    compiled = compile_terraform(resolved)
    width = max((len(n) for n in compiled), default=0)
    lines = ["catalog = {"]
    for name, entry in compiled.items():
        lines.append(f"  {name:<{width}} = {_hcl_value(entry)}")
    lines.append("}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------
# show
# ------------------------------------------------------------------------------------------


def _registry_entry(target: dict[str, Any]) -> str | None:
    """Where the Agent Gateway finds this target, for ``show``."""
    group = _registry_group(target)
    if group and _is_adopted_agent(target):
        return f"{group} (adopted: governance entry on the engine's URLs, per-target caller list)"
    if group:
        return f"{group} (per-target caller list)"
    if not target.get("example") and target["deploy"].get("managed") is False and _is_system_endpoint(target):
        return "Google API entry (layer 4; only agents that declare the API in google_apis)"
    return None


def entry_provenance(resolved: Resolved, section: str, name: str) -> dict[str, Any]:
    """Where an entry and each of its externally contributed (or shadowed / overridden) fields came from."""
    key = f"{section}.{name}"
    prefix = key + "."
    provenance = resolved.provenance
    return {
        "entry": provenance.get(key),
        "fields": {k[len(prefix):]: provenance[k] for k in sorted(provenance) if k.startswith(prefix)},
    }


def inventory_rows(resolved: Resolved) -> list[dict[str, Any]]:
    """Discovered (unadopted) inventory entries: what an external source reports, never compiled."""
    rows = []
    for name in sorted(resolved.inventory):
        entry = resolved.inventory[name]
        record = resolved.provenance.get(f"inventory.{name}") or {}
        rows.append({
            "name": name,
            "kind": entry["kind"],
            "source": record.get("source"),
            "origin": record.get("origin"),
            "id": (entry.get("registry") or {}).get("id"),
            "owner_team": entry.get("owner_team"),
            "description": entry.get("description"),
            "endpoint": (entry.get("deploy") or {}).get("endpoint"),
            "runtime": entry.get("runtime"),
            "compiled": False,
        })
    return rows


def _validate_show_filters(
    resolved: Resolved,
    *,
    target: str | None = None,
    caller: str | None = None,
) -> None:
    if target and target not in resolved.targets:
        raise CatalogError(f"unknown target '{target}' (known: {', '.join(sorted(resolved.targets))})")
    if caller and caller not in resolved.callers and caller not in resolved.targets:
        raise CatalogError(f"unknown caller '{caller}'")


def show(
    resolved: Resolved,
    *,
    target: str | None = None,
    caller: str | None = None,
    ingress: dict[str, Any] | None = None,
    provenance: bool = False,
) -> dict[str, Any]:
    """Who can call each target, through which gateway, and who pays.

    ``ingress`` is env.yaml's ``gateways`` block (default backend + host_rules): the entry-point
    backend of each deployed host. ``provenance`` adds, per target, where the entry and each
    externally contributed field came from and, without a target or caller filter, the teams with
    their projects (:func:`team_rows`).
    """
    _validate_show_filters(resolved, target=target, caller=caller)
    ingress = ingress or {}
    rows = []
    for name in sorted(resolved.targets):
        if target and name != target:
            continue
        t = resolved.targets[name]
        compiled_callers, _ = _compiled_callers(resolved, t)
        # A model on a Google API host: the gateway enforces it through each agent's google_apis.
        google_api = None
        if not t.get("example") and t["deploy"].get("managed") is False and _is_system_endpoint(t):
            google_api = google_api_for_host(endpoint_host(t["deploy"]["endpoint"]))
        entry_callers = []
        for c, grant in (t.get("callers") or {}).items():
            if caller and c != caller:
                continue
            grant = grant or {}
            team = caller_team(resolved.document, c)
            if c in resolved.targets:
                identity = "workload (agent)"
            else:
                identity = resolved.callers[c]["identity"]["type"]
            entry_callers.append(
                {
                    "caller": c,
                    "identity": identity,
                    "team": team,
                    "gateway": grant.get("gateway") or t.get("gateway"),
                    "pays": {
                        "team": team,
                        "cost_centers": grant.get("cost_centers")
                        or (resolved.teams.get(team) or {}).get("cost_centers", []),
                    },
                    "enforced": c in compiled_callers and (
                        _is_compiled(t) or _is_external(t) or _is_adopted_agent(t) or (
                            google_api is not None and c in resolved.targets
                            and google_api in google_apis_of(resolved.targets[c], resolved.policy)
                        )
                    ),
                    **({"tools": grant["tools"]} if grant.get("tools") else {}),
                    **({"quota": grant["quota"]} if grant.get("quota") else {}),
                    **({"product": grant["product"]} if grant.get("product") else {}),
                }
            )
        if caller and not entry_callers:
            continue
        deploy = t["deploy"]
        host_backend = None
        if _is_compiled(t):
            host_backend = (ingress.get("host_rules") or {}).get(name, ingress.get("default"))
        rows.append(
            {
                "target": name,
                "kind": t["kind"],
                "owner_team": t["owner_team"],
                "example": bool(t.get("example")),
                "deploy": deploy.get("unit") or deploy.get("endpoint"),
                "compiled": _is_compiled(t),
                "registry": _registry_entry(t),
                "gateway": t.get("gateway"),
                "ingress_backend": host_backend,
                **({"google_apis": google_apis_of(t, resolved.policy)} if t["kind"] in WORKLOAD_KINDS else {}),
                **({"adopted_from": ", ".join(resolved.adopted_by.get(name) or [resolved.adopted[name]])}
                   if name in resolved.adopted else {}),
                "callers": entry_callers,
                **({"provenance": entry_provenance(resolved, "targets", name)} if provenance else {}),
            }
        )
    return {
        "env": resolved.env,
        "policy": resolved.policy.get("attribution", {}),
        "targets": rows,
        **({"teams": team_rows(resolved)} if provenance and not target and not caller else {}),
    }


def team_rows(resolved: Resolved) -> list[dict[str, Any]]:
    """Teams with their cost centres, projects and provenance (``catalog show --provenance``)."""
    return [
        {
            "team": name,
            "cost_centers": list(team.get("cost_centers") or []),
            "projects": list(team.get("projects") or []),
            "provenance": entry_provenance(resolved, "teams", name),
        }
        for name, team in sorted(resolved.teams.items())
    ]


FINDING_KINDS = (
    "not-enforced",
    "unused",
    "wide-open",
    "unattributed",
    "route-mismatch",
    "example",
)


def findings(
    resolved: Resolved,
    *,
    target: str | None = None,
    caller: str | None = None,
    ingress: dict[str, Any] | None = None,
    wide_open_threshold: int = 50,
) -> list[dict[str, Any]]:
    """Return governance findings over ``resolved`` (empty list when clean).

    Finding kinds: ``not-enforced``, ``unused``, ``wide-open``, ``unattributed``,
    ``route-mismatch``, and ``example``. ``unattributed`` is emitted once per
    distinct caller lacking a team or cost center mapping within the scoped view
    (with ``targets`` listing all affected targets in sorted order).

    When ``target`` and/or ``caller`` are given, both are validated identically
    to :func:`show` and results are scoped to matching targets/grants while
    keeping each target's full caller count for ``wide-open`` detection.
    """
    if wide_open_threshold < 0:
        raise CatalogError("--wide-open-threshold must be non-negative")
    _validate_show_filters(resolved, target=target, caller=caller)
    # Keep full caller lists when filtering by caller so wide-open counts stay accurate.
    shown = show(resolved, target=target, ingress=ingress)
    out: list[dict[str, Any]] = []
    unattributed_by_caller: dict[str, dict[str, Any]] = {}
    for row in shown["targets"]:
        row_target = row["target"]
        callers = row["callers"]
        if caller:
            matched_callers = [c for c in callers if c["caller"] == caller]
            if not matched_callers:
                continue
        else:
            matched_callers = callers
        base = {
            "target": row_target,
            "target_kind": row["kind"],
            "owner_team": row["owner_team"],
            "gateway": row.get("gateway"),
        }
        if not callers:
            out.append({**base, "kind": "unused", "caller": None, "caller_team": None,
                        "via": row.get("gateway"), "detail": "0 callers"})
        if len(callers) > wide_open_threshold:
            out.append({**base, "kind": "wide-open", "caller": None, "caller_team": None,
                        "via": row.get("gateway"),
                        "detail": f"{len(callers)} callers (threshold {wide_open_threshold})"})
        ingress_backend = row.get("ingress_backend")
        if ingress_backend is not None and ingress_backend != row.get("gateway"):
            out.append({**base, "kind": "route-mismatch", "caller": None, "caller_team": None,
                        "via": row.get("gateway"),
                        "detail": f"gateway={row.get('gateway')} != ingress={ingress_backend}"})
        if row.get("example") or (not row.get("compiled") and not row.get("registry")):
            tags = []
            if row.get("example"):
                tags.append("[example]")
            if not row.get("compiled") and not row.get("registry"):
                tags.append("[not compiled]")
            out.append({**base, "kind": "example", "caller": None, "caller_team": None,
                        "via": row.get("gateway"), "detail": " ".join(tags)})
        for c in matched_callers:
            pays = c["pays"]
            if not c["enforced"]:
                out.append({**base, "kind": "not-enforced", "caller": c["caller"],
                            "caller_team": c["team"], "via": c.get("gateway"),
                            "detail": "declared only"})
            if not pays.get("team") or not pays.get("cost_centers"):
                cname = c["caller"]
                entry = unattributed_by_caller.get(cname)
                if entry is None:
                    unattributed_by_caller[cname] = {
                        **base,
                        "kind": "unattributed",
                        "caller": cname,
                        "caller_team": c["team"] or "-",
                        "via": c.get("gateway"),
                        "targets": [row_target],
                    }
                elif row_target not in entry["targets"]:
                    entry["targets"].append(row_target)
    for cname in sorted(unattributed_by_caller):
        entry = unattributed_by_caller[cname]
        affected = entry["targets"]
        if len(affected) == 1:
            entry["detail"] = "missing team or cost center mapping"
        else:
            entry["detail"] = f"missing team or cost center ({len(affected)} targets)"
        out.append(entry)
    return sorted(out, key=lambda f: (f["kind"], f["target"], f["caller"] or ""))
