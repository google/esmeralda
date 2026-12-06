# infrastructure/modules/5-workloads/factories/scion-reconcile/variables.tf

variable "governance_project_id" {
  description = "Governance project (layer-1 output governance_project_id): the job, its schedule, its service account and its alert policies live here, next to usage_events and the alert channels."
  type        = string
}

variable "factory_project_id" {
  description = "Agent factory project (layer-1 output factory_project_id), where the hub's Cloud Run IAP proxy runs."
  type        = string
}

variable "region" {
  description = "Region of the Cloud Run job and the Cloud Scheduler job (also the hub IAP proxy's region)."
  type        = string
}

variable "environment" {
  description = "Environment name (dev, prd): names the job, its service account and the alert policies."
  type        = string
}

variable "hub_url" {
  description = "IAP-protected https URL of the hub (output hub_url of factories/scion-hub-gke, or factories/scion-hub for the hub VM). The job signs its IAP JWTs for <hub_url>/*."
  type        = string

  validation {
    condition     = can(regex("^https://[^/]+/?$", var.hub_url))
    error_message = "hub_url must be the IAP proxy's https origin (https://<host>)."
  }
}

variable "hub_proxy_service_name" {
  description = "Cloud Run IAP proxy service of the hub (output proxy_service_name of factories/scion-hub-gke or factories/scion-hub): the job's service account gets roles/iap.httpsResourceAccessor on it, nothing else in the factory project."
  type        = string
}

variable "factory_projects" {
  description = "Team Scion project slug -> billed team (catalog factory_projects). The job reconciles these projects; each must be readable by its hub user (project-viewer, a manual hub step)."
  type        = map(string)

  validation {
    condition     = length(var.factory_projects) > 0
    error_message = "factory_projects is empty: the catalog declares no team Scion project for this environment."
  }
}

variable "governance_dataset_id" {
  description = "Dataset holding the usage_events view (layer-4 output governance_dataset_id)."
  type        = string
}

variable "usage_dataset_id" {
  description = "Dataset holding the usage landing tables the usage_events view reads (layer-4 output usage_dataset_id)."
  type        = string
}

variable "image" {
  description = "factory-reconcile image (the esmeralda CLI, apps/jobs/factory-reconcile) in Artifact Registry: tag (resolved to its digest at plan time) or digest. Built by `esmeralda build scion`."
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

variable "schedule" {
  description = "Cloud Scheduler cron (UTC) of the daily run; each run checks the previous UTC day."
  type        = string
  default     = "30 6 * * *"
}

variable "notification_channels" {
  description = "Alert channels (layer-4 output alert_notification_channels, in the governance project)."
  type        = list(string)
  default     = []
}
