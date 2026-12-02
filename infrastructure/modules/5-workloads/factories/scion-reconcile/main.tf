# infrastructure/modules/5-workloads/factories/scion-reconcile/main.tf
#
# Daily agent factory run reconciliation (`esmeralda factory reconcile --scheduled`): a Cloud Run job
# in the governance project, started every day by Cloud Scheduler, compares the previous UTC day's
# usage records (usage_events) with the Scion hub's agents and ancestry, and logs one structured
# entry. alerts.tf turns a discrepancy entry and any failure into incidents on the layer-4 channels.
#
# How the job reaches the IAP-protected hub without a human, a stored key or a Scion token: its own
# service account signs a short-lived JWT through the IAM Credentials API (signJwt on itself,
# audience <hub_url>/*), IAP accepts it (roles/iap.httpsResourceAccessor on the proxy only) and
# hands the hub a signed assertion with the account's email, and the hub provisions that email as an
# ordinary user. Reading the team projects then takes the hub's project-viewer role on each of them:
# a manual hub step (runbook), because the hub has no declarative role bindings. Until it is done the
# job fails loudly (the failure alert names the projects).

locals {
  job_name     = "esmeralda-factory-reconcile-${var.environment}"
  account_id   = "sa-factory-reconcile-${var.environment}"
  apis         = toset(["run.googleapis.com", "cloudscheduler.googleapis.com", "iamcredentials.googleapis.com"])
  labels       = { "esmeralda-component" = "factory-reconcile", "esmeralda-env" = var.environment }
  projects_env = jsonencode(var.factory_projects)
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
# identity: read usage_events, open the hub through IAP, start its own job
# ------------------------------------------------------------------------------------------

resource "google_service_account" "reconciler" {
  project      = var.governance_project_id
  account_id   = local.account_id
  display_name = "Esmeralda factory reconcile (${var.environment})"
  description  = "Runs ${local.job_name}: reads usage_events, opens the factory hub through IAP as itself (hub project-viewer on the team projects), writes nothing."
}

resource "google_project_iam_member" "job_user" {
  project = var.governance_project_id
  role    = "roles/bigquery.jobUser"
  member  = "serviceAccount:${google_service_account.reconciler.email}"
}

# usage_events is a view in the governance dataset over the usage landing tables: both are read.
resource "google_bigquery_dataset_iam_member" "viewer" {
  for_each   = toset([var.governance_dataset_id, var.usage_dataset_id])
  project    = var.governance_project_id
  dataset_id = each.value
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.reconciler.email}"
}

# signJwt on itself only (IAP service account JWT); no key is ever created.
resource "google_service_account_iam_member" "self_sign" {
  service_account_id = google_service_account.reconciler.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.reconciler.email}"
}

# Through IAP to the hub proxy, and nowhere else in the factory project.
resource "google_iap_web_cloud_run_service_iam_member" "hub_access" {
  project                = var.factory_project_id
  location               = var.region
  cloud_run_service_name = var.hub_proxy_service_name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "serviceAccount:${google_service_account.reconciler.email}"
}

# ------------------------------------------------------------------------------------------
# job and schedule
# ------------------------------------------------------------------------------------------

resource "google_cloud_run_v2_job" "reconcile" {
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
      service_account = google_service_account.reconciler.email
      timeout         = "600s"
      # A failed check is retried once (transient hub or BigQuery errors); a check that ran exits 0,
      # discrepancies included (the WARNING log entry is the alert).
      max_retries = 1

      containers {
        image = local.image_by_digest
        args  = ["factory", "reconcile", "--scheduled"]

        env {
          name  = "ESMERALDA_ENV"
          value = var.environment
        }
        env {
          name  = "ESMERALDA_FACTORY_HUB_URL"
          value = trimsuffix(var.hub_url, "/")
        }
        env {
          name  = "ESMERALDA_FACTORY_HUB_SA"
          value = google_service_account.reconciler.email
        }
        env {
          name  = "ESMERALDA_FACTORY_PROJECTS"
          value = local.projects_env
        }
        env {
          name  = "ESMERALDA_GOVERNANCE_PROJECT"
          value = var.governance_project_id
        }
        env {
          name  = "ESMERALDA_USAGE_DATASET"
          value = var.governance_dataset_id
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
  name     = google_cloud_run_v2_job.reconcile.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.reconciler.email}"
}

resource "google_cloud_scheduler_job" "daily" {
  project     = var.governance_project_id
  region      = var.region
  name        = local.job_name
  description = "Daily agent factory run reconciliation (previous UTC day); see the ${local.job_name} Cloud Run job."
  schedule    = var.schedule
  time_zone   = "Etc/UTC"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.governance_project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.reconcile.name}:run"

    oauth_token {
      service_account_email = google_service_account.reconciler.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.scheduler_invoker]
}
