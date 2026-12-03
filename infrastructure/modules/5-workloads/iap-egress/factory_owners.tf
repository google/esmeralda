# infrastructure/modules/5-workloads/iap-egress/factory_owners.tf
# ====================================================================
# Agent factory: agent -> owner team, next to principal_teams.
# --------------------------------------------------------------------
# A factory run is billed to the team whose Scion project started it: its service account
# (fa-<team>-<agent>-<env>) has a principal_teams row with that team. Usage records name the agent
# as the workload. Reports that also want the team that maintains the agent join the workload name
# to this table (catalog/.resolved/<env>.json factory_agents: agent, owner team and its first cost
# centre), loaded like the principal_teams rows: one BigQuery script job creates the table in the
# governance dataset when missing and replaces its `source = 'catalog'` rows, with a job id that only
# changes with the rows (a re-apply with unchanged rows is a no-op).
# ====================================================================

locals {
  factory_owners_table = "${join(".", slice(split(".", var.principal_teams_table), 0, 2))}.factory_agent_owners"
  factory_owners_values = join(",\n  ", [
    for o in var.factory_agent_owners :
    "(${jsonencode(o.agent)}, ${jsonencode(o.owner_team)}, ${jsonencode(try(o.cost_centers[0], ""))}, 'catalog')"
  ])
  factory_owners_sql = join("\n", compact([
    "CREATE TABLE IF NOT EXISTS `${local.factory_owners_table}` (agent STRING NOT NULL, owner_team STRING NOT NULL, owner_cost_center STRING, source STRING NOT NULL)",
    "OPTIONS (description = \"Agent factory: agent (usage records' workload_name) -> the team that maintains it. Written by the iap-egress unit from the catalog; the paying team comes from principal_teams.\");",
    "BEGIN TRANSACTION;",
    "DELETE FROM `${local.factory_owners_table}` WHERE source = 'catalog';",
    length(var.factory_agent_owners) == 0 ? "" : join("\n", [
      "INSERT INTO `${local.factory_owners_table}` (agent, owner_team, owner_cost_center, source)",
      "SELECT * FROM UNNEST(ARRAY<STRUCT<agent STRING, owner_team STRING, owner_cost_center STRING, source STRING>>[",
      "  ${local.factory_owners_values}",
      "]);",
    ]),
    "COMMIT TRANSACTION;",
  ]))
  factory_owners_enabled = var.attribution_enabled && length(var.factory_agent_owners) > 0
}

resource "random_id" "factory_agent_owners_load" {
  count       = local.factory_owners_enabled ? 1 : 0
  byte_length = 4
  keepers = {
    sql = sha256(local.factory_owners_sql)
  }
}

resource "google_bigquery_job" "factory_agent_owners" {
  count    = local.factory_owners_enabled ? 1 : 0
  project  = var.governance_project_id
  location = var.bigquery_location
  job_id   = "esmeralda_factory_agent_owners_${substr(sha256(local.factory_owners_sql), 0, 12)}_${random_id.factory_agent_owners_load[0].hex}"

  labels = {
    writer = "catalog"
  }

  query {
    query              = local.factory_owners_sql
    use_legacy_sql     = false
    create_disposition = ""
    write_disposition  = ""
  }

  lifecycle {
    precondition {
      condition     = var.principal_teams_table != ""
      error_message = "factory_agent_owners needs principal_teams_table (<project>.<dataset>.principal_teams, layer 4 outputs): the owners table goes to the same dataset."
    }
  }
}
