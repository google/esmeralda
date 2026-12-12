variable "project_id" {
  type        = string
  description = "The project ID to deploy the test VM in (Service project)"
}

variable "region" {
  type        = string
  description = "GCP Region"
  default     = "us-central1"
}

variable "zone" {
  type        = string
  description = "GCP Zone"
  default     = "us-central1-f"
}

variable "subnet_id" {
  type        = string
  description = "The subnetwork self link to attach the network interface to (Shared VPC core subnet)"
}

variable "service_account_email" {
  type        = string
  description = "The service account email to associate with the VM"
}

variable "environment" {
  type        = string
  description = "Deployment environment"
}

variable "entrypoint_domain" {
  type        = string
  description = "Private DNS name of the entry point"
}

variable "entrypoint_address" {
  type        = string
  description = "Reserved entry point IP that the private name must resolve to"
}

variable "internal_ca_cert_pem" {
  type        = string
  description = "Public certificate of the internal CA used to verify the entry point"
}

variable "governance_project_id" {
  type        = string
  description = "Project hosting the governance metrics scope and alert policy"
}

variable "alert_notification_channels" {
  type        = list(string)
  description = "Governance notification channels for entry point health incidents"
}
