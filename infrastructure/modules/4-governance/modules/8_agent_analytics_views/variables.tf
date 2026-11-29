variable "governance_project_id" {
  description = "Governance project that holds the central telemetry dataset."
  type        = string
}

variable "dataset_id" {
  description = "Central telemetry dataset the agents write their events into (esmeralda_telemetry_logs_<env>)."
  type        = string
}

variable "event_tables" {
  description = "BigQuery Agent Analytics events tables in dataset_id that get the per-event-type views (<agent with underscores>_events, the EVENTS_TABLE_ID of the agent modules)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for t in var.event_tables : can(regex("^[a-z0-9_]+_events$", t))])
    error_message = "event_tables entries are table IDs that end in _events (lower case, digits and underscores)."
  }
}
