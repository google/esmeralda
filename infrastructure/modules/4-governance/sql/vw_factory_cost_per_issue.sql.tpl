-- vw_factory_cost_per_issue: agent factory token usage, estimated cost across all attempts
-- (including failed runs), agent role split, cache hit ratio, and GitHub resolution outcome per issue.
--
-- Sources:
--   * usage_events           gateway-emitted llm.call records (source = 'gateway') carrying factory
--                            run metadata (run_issue / run_root, billing_team, run_agent, tokens)
--   * vw_principal_teams     verified caller -> paying team fallback when billing_team is absent
--   * factory_agent_owners   agent -> owner_team (the team maintaining the agent)
--   * factory_issue_outcomes GitHub issue resolution state, fork/upstream PR numbers and attempts
--                            (synced by `esmeralda factory outcomes`)
--
-- est_cost_usd uses the exact same list-price estimate as vw_factory_hourly_cost and
-- vw_monthly_agent_chargeback (Gemini 3.7 Flash tier: $0.075/1M uncached input, $0.01875/1M cached
-- input, $0.30/1M output & reasoning). Update all views together to match your contract.
WITH
owners AS (
  SELECT agent, ANY_VALUE(owner_team) AS owner_team, ANY_VALUE(owner_cost_center) AS owner_cost_center
  FROM `${dataset_id}.factory_agent_owners`
  GROUP BY agent
),

principals AS (
  SELECT principal, ANY_VALUE(team) AS team
  FROM `${dataset_id}.vw_principal_teams`
  WHERE principal_type != 'gcp_project'
  GROUP BY principal
),

issue_calls AS (
  SELECT
    u.record_id,
    u.timestamp,
    u.run_root,
    u.run_id,
    u.run_issue,
    REGEXP_EXTRACT(u.run_issue, r'^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#') AS declared_repo,
    SAFE_CAST(REGEXP_EXTRACT(u.run_issue, r'([0-9]+)$') AS INT64) AS issue_number,
    COALESCE(
      NULLIF(u.billing_team, ''),
      IF(u.caller_verified, COALESCE(NULLIF(u.caller_team, ''), p.team), NULL),
      'unattributed'
    ) AS billing_team,
    REPLACE(LOWER(COALESCE(u.run_agent, u.workload_name, u.agent_name, 'unknown')), '_', '-') AS agent_key,
    COALESCE(o.owner_team, NULLIF(u.workload_team, ''), 'unattributed') AS owner_team,
    COALESCE(u.response_model, u.request_model, 'gemini-3.7-flash') AS model,
    COALESCE(u.input_tokens, 0) AS input_tokens,
    COALESCE(u.cached_tokens, 0) AS cached_input_tokens,
    COALESCE(u.output_tokens, 0) AS output_tokens,
    COALESCE(u.reasoning_tokens, 0) AS reasoning_tokens,
    COALESCE(u.input_tokens, 0) + COALESCE(u.output_tokens, 0) AS total_tokens
  FROM `${dataset_id}.usage_events` AS u
  LEFT JOIN principals AS p
    ON u.caller_verified AND p.principal = u.caller_principal
  LEFT JOIN owners AS o
    ON o.agent = REPLACE(LOWER(COALESCE(u.run_agent, u.workload_name, u.agent_name)), '_', '-')
  WHERE u.event = 'llm.call'
    AND u.source = 'gateway'
    AND (u.run_issue IS NOT NULL OR u.run_root IS NOT NULL)
    AND SAFE_CAST(REGEXP_EXTRACT(u.run_issue, r'([0-9]+)$') AS INT64) IS NOT NULL
),

priced_calls AS (
  SELECT
    *,
    CASE
      WHEN REGEXP_CONTAINS(agent_key, r'(^|-)lead($|-)') THEN 'lead'
      WHEN REGEXP_CONTAINS(agent_key, r'(^|-)builder($|-)') THEN 'builder'
      WHEN REGEXP_CONTAINS(agent_key, r'(^|-)reviewer($|-)') THEN 'reviewer'
      ELSE 'other'
    END AS agent_role,
    ((GREATEST(input_tokens - cached_input_tokens, 0) / 1000000.0) * 0.075) +
    ((cached_input_tokens / 1000000.0) * 0.01875) +
    ((GREATEST(output_tokens - reasoning_tokens, 0) / 1000000.0) * 0.30) +
    ((reasoning_tokens / 1000000.0) * 0.30) AS est_cost_usd
  FROM issue_calls
),

owner_costs AS (
  SELECT
    issue_number,
    billing_team,
    owner_team,
    SUM(est_cost_usd) AS owner_cost_usd
  FROM priced_calls
  GROUP BY issue_number, billing_team, owner_team
),

primary_owners AS (
  SELECT
    issue_number,
    billing_team,
    ARRAY_AGG(owner_team ORDER BY owner_cost_usd DESC, owner_team ASC LIMIT 1)[SAFE_OFFSET(0)] AS primary_owner_team,
    ARRAY_AGG(owner_team ORDER BY owner_cost_usd DESC, owner_team ASC) AS owner_teams
  FROM owner_costs
  GROUP BY issue_number, billing_team
),

issue_usage AS (
  SELECT
    issue_number,
    billing_team,
    ARRAY_AGG(declared_repo IGNORE NULLS LIMIT 1)[SAFE_OFFSET(0)] AS declared_repo,
    MIN(timestamp) AS first_run_at,
    MAX(timestamp) AS last_run_at,
    COUNT(1) AS total_llm_calls,
    COUNT(DISTINCT COALESCE(NULLIF(run_root, ''), NULLIF(run_id, ''), record_id)) AS root_run_count,
    SUM(input_tokens) AS input_tokens,
    SUM(cached_input_tokens) AS cached_input_tokens,
    SUM(output_tokens) AS output_tokens,
    SUM(reasoning_tokens) AS reasoning_tokens,
    SUM(total_tokens) AS total_tokens,
    SUM(est_cost_usd) AS total_est_cost_usd,
    SUM(IF(agent_role = 'lead', est_cost_usd, 0.0)) AS lead_cost_usd,
    SUM(IF(agent_role = 'builder', est_cost_usd, 0.0)) AS builder_cost_usd,
    SUM(IF(agent_role = 'reviewer', est_cost_usd, 0.0)) AS reviewer_cost_usd,
    SUM(IF(agent_role = 'other', est_cost_usd, 0.0)) AS other_cost_usd,
    ARRAY_AGG(DISTINCT model IGNORE NULLS ORDER BY model) AS models_used
  FROM priced_calls
  GROUP BY issue_number, billing_team
),

latest_outcomes AS (
  SELECT
    repo,
    issue_number,
    issue_title,
    issue_state,
    fork_pr_numbers,
    upstream_pr_numbers,
    resolved,
    resolved_at,
    first_pr_at,
    issue_size,
    attempts,
    synced_at,
    team,
    source
  FROM `${dataset_id}.factory_issue_outcomes`
  QUALIFY ROW_NUMBER() OVER (PARTITION BY repo, issue_number ORDER BY synced_at DESC) = 1
)

SELECT
  TIMESTAMP_TRUNC(COALESCE(o.resolved_at, u.last_run_at, o.synced_at), MONTH) AS billing_month,
  COALESCE(o.repo, u.declared_repo, 'unknown') AS repo,
  COALESCE(u.issue_number, o.issue_number) AS issue_number,
  o.issue_title,
  COALESCE(o.issue_state, 'unknown') AS issue_state,
  o.issue_size,
  COALESCE(u.billing_team, NULLIF(o.team, ''), 'unattributed') AS billing_team,
  COALESCE(po.primary_owner_team, 'unattributed') AS owner_team,
  COALESCE(po.owner_teams, ARRAY<STRING>[]) AS owner_teams,
  COALESCE(o.resolved, FALSE) AS resolved,
  o.resolved_at,
  COALESCE(o.fork_pr_numbers, ARRAY<INT64>[]) AS fork_pr_numbers,
  COALESCE(o.upstream_pr_numbers, ARRAY<INT64>[]) AS upstream_pr_numbers,
  COALESCE(u.root_run_count, 0) AS root_run_count,
  GREATEST(COALESCE(o.attempts, 0), COALESCE(u.root_run_count, 0)) AS attempt_count,
  COALESCE(u.total_llm_calls, 0) AS total_llm_calls,
  SAFE_DIVIDE(
    COALESCE(u.total_llm_calls, 0),
    NULLIF(GREATEST(COALESCE(o.attempts, 0), COALESCE(u.root_run_count, 0)), 0)
  ) AS llm_calls_per_attempt,
  COALESCE(u.input_tokens, 0) AS input_tokens,
  COALESCE(u.cached_input_tokens, 0) AS cached_input_tokens,
  COALESCE(u.output_tokens, 0) AS output_tokens,
  COALESCE(u.reasoning_tokens, 0) AS reasoning_tokens,
  COALESCE(u.total_tokens, 0) AS total_tokens,
  SAFE_DIVIDE(COALESCE(u.cached_input_tokens, 0), NULLIF(COALESCE(u.input_tokens, 0), 0)) * 100 AS cache_hit_ratio_pct,
  COALESCE(u.total_est_cost_usd, 0.0) AS total_est_cost_usd,
  IF(COALESCE(o.resolved, FALSE), COALESCE(u.total_est_cost_usd, 0.0), CAST(NULL AS FLOAT64)) AS cost_per_resolved_issue_usd,
  COALESCE(u.lead_cost_usd, 0.0) AS lead_cost_usd,
  COALESCE(u.builder_cost_usd, 0.0) AS builder_cost_usd,
  COALESCE(u.reviewer_cost_usd, 0.0) AS reviewer_cost_usd,
  COALESCE(u.other_cost_usd, 0.0) AS other_cost_usd,
  COALESCE(u.models_used, ARRAY<STRING>[]) AS models_used,
  u.first_run_at,
  u.last_run_at,
  o.first_pr_at,
  IF(
    o.first_pr_at IS NOT NULL AND u.first_run_at IS NOT NULL AND o.first_pr_at >= u.first_run_at,
    TIMESTAMP_DIFF(o.first_pr_at, u.first_run_at, MINUTE),
    CAST(NULL AS INT64)
  ) AS time_to_pr_minutes,
  u.issue_number IS NOT NULL AS has_usage,
  o.issue_number IS NOT NULL AS has_outcome,
  o.synced_at AS outcome_synced_at
FROM issue_usage AS u
LEFT JOIN primary_owners AS po
  ON po.issue_number = u.issue_number AND po.billing_team = u.billing_team
FULL OUTER JOIN latest_outcomes AS o
  ON u.issue_number = o.issue_number
