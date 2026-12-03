-- Agent factory hourly budget check (BigQuery scheduled query, run by the Data Transfer Service every hour).
--
-- 1. Rolls vw_factory_hourly_cost up to one row per (hour, billed team) for the last ${lookback_hours}
--    complete hours and MERGEs it into factory_hourly_spend, so usage records that land late still
--    correct the table on the next runs.
-- 2. Compares the hour that just ended with each billed team's budget (a team's own budget, else the
--    default; 0 = no budget). 'unattributed' is a billed team like any other: spend nobody pays for is
--    checked against the default budget too.
-- 3. If any team is over budget, the run fails with a message that starts with ${marker}. The
--    Data Transfer Service logs the failure (resource.type = bigquery_dts_config, severity ERROR) and
--    the layer-4 log-match alert on that marker notifies the governance channels.
-- @run_time is the scheduled time of the run (the Data Transfer Service sets it).
DECLARE window_end TIMESTAMP DEFAULT TIMESTAMP_TRUNC(@run_time, HOUR);
DECLARE over_budget STRING;

MERGE `${dataset_id}.factory_hourly_spend` AS t
USING (
  WITH budgets AS (
%{ if length(team_usd) == 0 ~}
    SELECT CAST(NULL AS STRING) AS team, CAST(NULL AS FLOAT64) AS usd
    LIMIT 0
%{ else ~}
    SELECT team, usd
    FROM UNNEST([
%{ for i, team in sort(keys(team_usd)) ~}
      STRUCT(${jsonencode(team)} AS team, CAST(${team_usd[team]} AS FLOAT64) AS usd)${i < length(team_usd) - 1 ? "," : ""}
%{ endfor ~}
    ])
%{ endif ~}
  ),
  hourly AS (
    SELECT
      hour,
      billed_team,
      SUM(llm_calls) AS llm_calls,
      SUM(input_tokens) AS input_tokens,
      SUM(cached_tokens) AS cached_tokens,
      SUM(output_tokens) AS output_tokens,
      SUM(est_cost_usd) AS est_cost_usd,
      SUM(IF(verified, est_cost_usd, 0)) AS verified_cost_usd
    FROM `${dataset_id}.vw_factory_hourly_cost`
    WHERE hour >= TIMESTAMP_SUB(window_end, INTERVAL ${lookback_hours} HOUR)
      AND hour < window_end
    GROUP BY hour, billed_team
  )
  SELECT
    h.*,
    COALESCE(b.usd, CAST(${default_usd} AS FLOAT64)) AS budget_usd
  FROM hourly AS h
  LEFT JOIN budgets AS b
    ON b.team = h.billed_team
) AS s
ON t.hour = s.hour AND t.billed_team = s.billed_team
WHEN MATCHED THEN UPDATE SET
  llm_calls = s.llm_calls,
  input_tokens = s.input_tokens,
  cached_tokens = s.cached_tokens,
  output_tokens = s.output_tokens,
  est_cost_usd = s.est_cost_usd,
  verified_cost_usd = s.verified_cost_usd,
  budget_usd = s.budget_usd,
  over_budget = s.budget_usd > 0 AND s.est_cost_usd > s.budget_usd,
  updated_at = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT
  (hour, billed_team, llm_calls, input_tokens, cached_tokens, output_tokens, est_cost_usd, verified_cost_usd, budget_usd, over_budget, updated_at)
VALUES
  (s.hour, s.billed_team, s.llm_calls, s.input_tokens, s.cached_tokens, s.output_tokens, s.est_cost_usd, s.verified_cost_usd, s.budget_usd,
   s.budget_usd > 0 AND s.est_cost_usd > s.budget_usd, CURRENT_TIMESTAMP());

SET over_budget = (
  SELECT STRING_AGG(FORMAT('%s spent %.4f USD (budget %.4f USD, %d calls)', billed_team, est_cost_usd, budget_usd, llm_calls), '; ' ORDER BY billed_team)
  FROM `${dataset_id}.factory_hourly_spend`
  WHERE hour = TIMESTAMP_SUB(window_end, INTERVAL 1 HOUR)
    AND over_budget
);

IF over_budget IS NOT NULL THEN
  RAISE USING MESSAGE = CONCAT(
    '${marker} hour=', FORMAT_TIMESTAMP('%Y-%m-%dT%H:00Z', TIMESTAMP_SUB(window_end, INTERVAL 1 HOUR)), ' ', over_budget
  );
END IF;
