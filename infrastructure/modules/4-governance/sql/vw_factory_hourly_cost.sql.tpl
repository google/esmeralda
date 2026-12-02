-- vw_factory_hourly_cost: agent factory token usage and estimated cost per hour, built on vw_usage_billable.
--
-- A factory unit is a billable unit whose agent (the usage record's workload name) is listed in
-- factory_agent_owners (the catalog's factory agents, loaded by the iap-egress unit), or whose caller is
-- a service account of the factory project. Each row is one (hour, billed team, agent, model, caller):
--   billed_team        who pays: the same attribution as vw_monthly_agent_chargeback (the team of the
--                      verified caller, from principal_teams for the (team x agent) service accounts).
--                      Units that fall back to 'unattributed' stay in the view, with `attribution` saying why
--   owner_team         the team that maintains the agent (factory_agent_owners), and its cost centre
--   verified           true only when the caller itself was verified
-- est_cost_usd uses the same list-price estimate as vw_monthly_agent_chargeback (Gemini 3.7 Flash tier for
-- every model): update both to your contract. It is an estimate, not billing export data.
WITH
owners AS (
  SELECT agent, ANY_VALUE(owner_team) AS owner_team, ANY_VALUE(owner_cost_center) AS owner_cost_center
  FROM `${dataset_id}.factory_agent_owners`
  GROUP BY agent
),

factory_units AS (
  SELECT
    TIMESTAMP_TRUNC(b.timestamp, HOUR) AS hour,
    b.billed_team,
    b.agent_id,
    o.owner_team,
    o.owner_cost_center,
    COALESCE(b.model, 'gemini-3.7-flash') AS model,
    b.verified,
    b.attribution,
    b.caller_principal,
    b.llm_calls,
    b.input_tokens,
    b.cached_tokens,
    b.output_tokens,
    b.reasoning_tokens,
    b.total_tokens,
    ((GREATEST(b.input_tokens - b.cached_tokens, 0) / 1000000.0) * 0.075) +
    ((b.cached_tokens / 1000000.0) * 0.01875) +
    ((GREATEST(b.output_tokens - b.reasoning_tokens, 0) / 1000000.0) * 0.30) +
    ((b.reasoning_tokens / 1000000.0) * 0.30) AS est_cost_usd
  FROM `${dataset_id}.vw_usage_billable` AS b
  LEFT JOIN owners AS o
    ON o.agent = b.agent_key
  WHERE o.agent IS NOT NULL
%{ if factory_project_id != "" ~}
    OR ENDS_WITH(LOWER(b.caller_principal), ${jsonencode("@${factory_project_id}.iam.gserviceaccount.com")})
%{ endif ~}
)

SELECT
  hour,
  billed_team,
  agent_id,
  owner_team,
  owner_cost_center,
  model,
  SUM(llm_calls) AS llm_calls,
  COUNT(1) AS billable_units,
  SUM(input_tokens) AS input_tokens,
  SUM(cached_tokens) AS cached_tokens,
  SUM(output_tokens) AS output_tokens,
  SUM(reasoning_tokens) AS reasoning_tokens,
  SUM(total_tokens) AS total_tokens,
  SUM(est_cost_usd) AS est_cost_usd,
  verified,
  attribution,
  caller_principal
FROM factory_units
GROUP BY hour, billed_team, agent_id, owner_team, owner_cost_center, model, verified, attribution, caller_principal
