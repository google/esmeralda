# infrastructure/modules/5-workloads/factories/scion-outcomes/variables.tf

variable "governance_project_id" {
  description = "Governance project (layer-1 output governance_project_id): the job, its schedule, its service account and its alert policy live here, next to factory_issue_outcomes and the alert channels."
  type        = string
}

variable "region" {
  description = "Region of the Cloud Run job and the Cloud Scheduler job."
  type        = string
}

variable "environment" {
  description = "Environment name (dev, prd): names the job, its service account and the alert policy."
  type        = string
}

variable "governance_dataset_id" {
  description = "Dataset holding usage_events and factory_issue_outcomes (layer-4 output governance_dataset_id)."
  type        = string
}

variable "usage_dataset_id" {
  description = "Dataset holding the raw usage landing tables behind usage_events (layer-4 output usage_dataset_id); granted read-only viewer."
  type        = string
}

variable "image" {
  description = "esmeralda CLI image (reuses factory-reconcile, apps/jobs/factory-reconcile) in Artifact Registry: tag (resolved to its digest at plan time) or digest. Built by `esmeralda build scion`."
  type        = string
}

variable "artifact_project_id" {
  description = "Layer-0 CI/CD project holding the image repository."
  type        = string
}

variable "artifact_region" {
  description = "Region of the image repository."
  type        = string
}

variable "artifact_repository_id" {
  description = "Image repository (layer-0 dev or release repository): the governance project's Cloud Run service agent gets repository-scoped reader on it to pull the job image."
  type        = string
}

variable "github_repo" {
  description = "Upstream GitHub repository (owner/name) whose issues and merged PRs are synced."
  type        = string
  default     = "google/esmeralda"

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repo))
    error_message = "github_repo must be formatted as owner/name."
  }
}

variable "github_fork_repo" {
  description = "Optional fork GitHub repository (owner/name) to scan for draft/fork PRs referencing upstream issues."
  type        = string
  default     = ""

  validation {
    condition     = var.github_fork_repo == "" || can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_fork_repo))
    error_message = "github_fork_repo must be empty or formatted as owner/name."
  }
}

variable "default_team" {
  description = "Optional default paying catalog team for synced issue rows without usage_events history."
  type        = string
  default     = ""
}

variable "schedule" {
  description = "Cloud Scheduler cron (UTC) of the daily outcomes sync."
  type        = string
  default     = "0 7 * * *"
}

variable "notification_channels" {
  description = "Alert channels (layer-4 output alert_notification_channels, in the governance project)."
  type        = list(string)
  default     = []
}
