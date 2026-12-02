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

"""The Esmeralda catalog: resolve, compile and inspect (``esmeralda catalog resolve|show``).

The catalog says which targets exist (agents, MCP servers, models, legacy APIs), who owns them,
who may call them, through which gateway, and who pays. It is defined by
``contracts/catalog.schema.json`` and assembled from the sources listed in ``catalog/sources.yaml``:

1. **Resolve** (:func:`resolve`): merge the sources in order, apply ``environments/<env>.yaml``,
   apply the policy defaults, validate against the schema and the cross-references (unknown teams,
   callers or dimensions, duplicates fail).
2. **Compile** (:func:`compile_terraform`): the map the Terraform units consume today (``kind``,
   ``unit``, ``token``, ``probe``, ``timeout``, ``callers``), written to
   ``catalog/.resolved/<env>.json`` and decoded by ``infrastructure/live/<env>/env.yaml``. The
   runtime never reads the catalog sources directly. :func:`compile_iap_egress` derives, from the
   same callers, the Agent Gateway per-target ``roles/iap.egressor`` lists (``iap_egress`` in the
   same file, read by the ``iap-egress`` units), so one caller entry drives both Cloud Run /
   Agent Runtime IAM and the gateway. :func:`compile_external_targets` lists the Agent Registry
   entries of non-example ``managed: false`` targets (``external_targets``), whose caller lists are
   in ``iap_egress`` too. :func:`compile_adopted_targets` lists the governance registry entries of
   adopted Agent Runtime agents (``adopted_targets``, only when a catalog file adopts one): the
   gateway reads only the governance registry, so an adopted engine is re-registered there on URLs
   derived from its runtime resource. :func:`compile_google_apis` lists the Google API entries of the Agent
   Registry (``google_apis``): the policy baseline plus each agent's declared ``google_apis``,
   registered by layer 4; an agent reaches only the Google APIs it declares (plus the baseline).
   :func:`compile_attribution` derives the verified attribution
   block (``attribution``): the ``principal_teams`` rows (verified principal -> caller -> team),
   the shared identities, and the per-target allowlists of the in-process caller guard
   (``esmeralda.attribution``). :func:`compile_factory_agents` lists the agent factory's agents
   (``factory_agents``, empty unless ``policy.factory.enabled``): each agent's owner team, code,
   quota and allowed payers; :func:`compile_factory_identities` one service account per (paying team
   x agent), read by layer 3, the llm-gateway unit and the Scion sync.
3. **Inspect** (:func:`show`): who can call each target, through which gateway, and who pays.

External sources (Agent Registry, project labels, Backstage, custom adapters) are read from
committed snapshots (:class:`SnapshotSource`, ``catalog/snapshots/<source>/<env>.json``) that
``esmeralda catalog fetch`` writes; resolving never touches the network
(:mod:`esmeralda.catalog.snapshot`, :mod:`esmeralda.catalog.commands`). The built-in adapters for
live systems live in :mod:`esmeralda.catalog.adapters` (``project_labels``, ``agent_registry``,
``backstage``).
"""

from esmeralda.catalog import adapters  # noqa: F401  (registers the built-in live-source adapters)
from esmeralda.catalog.resolver import (
    FINDING_KINDS,
    GOOGLE_APIS,
    CatalogError,
    GoogleApi,
    Resolved,
    check_resolved,
    compile_adopted_targets,
    compile_attribution,
    compile_caller_allowlists,
    compile_external_targets,
    compile_factory_agents,
    compile_factory_identities,
    compile_factory_projects,
    compile_google_apis,
    compile_iap_egress,
    compile_principal_teams,
    compile_terraform,
    engine_urls,
    factory_agent_ref,
    factory_identity_ref,
    findings,
    render_hcl,
    render_resolved_file,
    resolve,
    resolved_path,
    runtime_principal,
    show,
    write_resolved,
)
from esmeralda.catalog.snapshot import Placeholders, SnapshotSource, SourceUnreachable
from esmeralda.catalog.sources import Layer, Source, register_source

__all__ = [
    "FINDING_KINDS",
    "GOOGLE_APIS",
    "CatalogError",
    "GoogleApi",
    "Layer",
    "Placeholders",
    "Resolved",
    "SnapshotSource",
    "Source",
    "SourceUnreachable",
    "check_resolved",
    "compile_adopted_targets",
    "compile_attribution",
    "compile_caller_allowlists",
    "compile_external_targets",
    "compile_factory_agents",
    "compile_factory_identities",
    "compile_factory_projects",
    "compile_google_apis",
    "compile_iap_egress",
    "compile_principal_teams",
    "compile_terraform",
    "engine_urls",
    "factory_agent_ref",
    "factory_identity_ref",
    "findings",
    "register_source",
    "render_hcl",
    "render_resolved_file",
    "resolve",
    "resolved_path",
    "runtime_principal",
    "show",
    "write_resolved",
]
