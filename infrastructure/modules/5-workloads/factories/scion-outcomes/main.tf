# infrastructure/modules/5-workloads/factories/scion-outcomes/main.tf
#
# Daily agent factory issue-outcomes sync (`esmeralda factory outcomes --scheduled`): a Cloud Run
# job in the governance project, started every day by Cloud Scheduler, queries GitHub issue/PR
# resolution state and historical usage_events (`run_issue`) and idempotently upserts rows into
# `factory_issue_outcomes` for `vw_factory_cost_per_issue`. alerts.tf turns any failure into an
# incident on the layer-4 notification channels.

locals {
  job_name   = "esmeralda-factory-outcomes-${var.environment}"
  account_id = "sa-factory-outcomes-${var.environment}"
  apis       = toset(["run.googleapis.com", "cloudscheduler.googleapis.com"])
  labels     = { "esmeralda-component" = "factory-outcomes", "esmeralda-env" = var.environment }
}

resource "google_project_service" "apis" {
  for_each           = local.apis
  project            = var.governance_project_id
  service            = each.value
  disable_on_destroy = false
}

# The governance project's Cloud Run service agent pulls the job image (repository-scoped reader).
resource "google_project_service_identity" "run" {
  provider = google-beta
  project  = var.governance_project_id
  service  = "run.googleapis.com"

  depends_on = [google_project_service.apis]
}

resource "google_artifact_registry_repository_iam_member" "run_agent_reader" {
  project    = var.artifact_project_id
  location   = var.artifact_region
  repository = var.artifact_repository_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_project_service_identity.run.email}"
}

# ------------------------------------------------------------------------------------------
# identity: run BigQuery jobs, edit governance dataset only, view usage dataset, run own job
# ------------------------------------------------------------------------------------------

resource "google_service_account" "outcomes" {
  project      = var.governance_project_id
  account_id   = local.account_id
  display_name = "Esmeralda factory issue outcomes (${var.environment})"
  description  = "Runs ${local.job_name}: reads usage_events and upserts GitHub issue outcomes into factory_issue_outcomes (governance dataset only)."
}

resource "google_project_iam_member" "job_user" {
  project = var.governance_project_id
  role    = "roles/bigquery.jobUser"
  member  = "serviceAccount:${google_service_account.outcomes.email}"
}

# Dataset-scoped write on governance_dataset_id only (for MERGE into factory_issue_outcomes).
resource "google_bigquery_dataset_iam_member" "governance_editor" {
  project    = var.governance_project_id
  dataset_id = var.governance_dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.outcomes.email}"
}

# Read-only access to the raw usage landing tables behind the usage_events view.
resource "google_bigquery_dataset_iam_member" "usage_viewer" {
  project    = var.governance_project_id
  dataset_id = var.usage_dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.outcomes.email}"
}

# ------------------------------------------------------------------------------------------
# job and schedule
# ------------------------------------------------------------------------------------------

resource "google_cloud_run_v2_job" "outcomes" {
  project             = var.governance_project_id
  location            = var.region
  name                = local.job_name
  labels              = local.labels
  deletion_protection = false

  template {
    labels      = local.labels
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.outcomes.email
      timeout         = "600s"
      max_retries     = 1

      containers {
        image = local.image_by_digest
        args  = ["factory", "outcomes", "--scheduled"]

        env {
          name  = "ESMERALDA_ENV"
          value = var.environment
        }
        env {
          name  = "ESMERALDA_GOVERNANCE_PROJECT"
          value = var.governance_project_id
        }
        env {
          name  = "ESMERALDA_USAGE_DATASET"
          value = var.governance_dataset_id
        }
        env {
          name  = "ESMERALDA_OUTCOMES_REPO"
          value = var.github_repo
        }
        env {
          name  = "ESMERALDA_OUTCOMES_FORK_REPO"
          value = var.github_fork_repo
        }
        env {
          name  = "ESMERALDA_OUTCOMES_TEAM"
          value = var.default_team
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }
      }
    }
  }

  depends_on = [
    google_project_service.apis,
    google_artifact_registry_repository_iam_member.run_agent_reader,
  ]
}

# Cloud Scheduler starts the job as the same account (run.invoker on this job only).
resource "google_cloud_run_v2_job_iam_member" "scheduler_invoker" {
  project  = var.governance_project_id
  location = var.region
  name     = google_cloud_run_v2_job.outcomes.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.outcomes.email}"
}

resource "google_cloud_scheduler_job" "daily" {
  project     = var.governance_project_id
  region      = var.region
  name        = local.job_name
  description = "Daily agent factory GitHub issue outcomes sync into BigQuery factory_issue_outcomes; see the ${local.job_name} Cloud Run job."
  schedule    = var.schedule
  time_zone   = "Etc/UTC"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.governance_project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.outcomes.name}:run"

    oauth_token {
      service_account_email = google_service_account.outcomes.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.scheduler_invoker]
}
