-- vw_factory_cost_per_issue_monthly: monthly rollup of vw_factory_cost_per_issue by billing_team
-- and primary owner_team, including median, p90, resolution rate, and effective cost per resolved
-- issue (total spend across all attempts, including failed/unresolved issues, divided by resolved
-- issues).
SELECT
  billing_month,
  billing_team,
  owner_team,
  COUNT(1) AS total_issues,
  COUNTIF(resolved) AS resolved_issues,
  SAFE_DIVIDE(COUNTIF(resolved), COUNT(1)) * 100 AS resolution_rate_pct,
  SUM(attempt_count) AS total_attempts,
  AVG(attempt_count) AS avg_attempts_per_issue,
  SUM(total_llm_calls) AS total_llm_calls,
  SUM(input_tokens) AS input_tokens,
  SUM(cached_input_tokens) AS cached_input_tokens,
  SUM(total_tokens) AS total_tokens,
  SAFE_DIVIDE(SUM(cached_input_tokens), NULLIF(SUM(input_tokens), 0)) * 100 AS cache_hit_ratio_pct,
  SUM(total_est_cost_usd) AS total_est_cost_usd,
  SUM(IF(resolved, total_est_cost_usd, 0.0)) AS resolved_issues_cost_usd,
  SAFE_DIVIDE(SUM(total_est_cost_usd), NULLIF(COUNTIF(resolved), 0)) AS effective_cost_per_resolved_issue_usd,
  APPROX_QUANTILES(total_est_cost_usd, 100)[SAFE_OFFSET(50)] AS median_cost_per_issue_usd,
  APPROX_QUANTILES(total_est_cost_usd, 100)[SAFE_OFFSET(90)] AS p90_cost_per_issue_usd,
  APPROX_QUANTILES(IF(resolved, total_est_cost_usd, NULL), 100)[SAFE_OFFSET(50)] AS median_cost_per_resolved_issue_usd,
  APPROX_QUANTILES(IF(resolved, total_est_cost_usd, NULL), 100)[SAFE_OFFSET(90)] AS p90_cost_per_resolved_issue_usd,
  SUM(lead_cost_usd) AS lead_cost_usd,
  SUM(builder_cost_usd) AS builder_cost_usd,
  SUM(reviewer_cost_usd) AS reviewer_cost_usd,
  SUM(other_cost_usd) AS other_cost_usd
FROM `${dataset_id}.vw_factory_cost_per_issue`
GROUP BY billing_month, billing_team, owner_team
