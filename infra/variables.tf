variable "region" {
  description = "AWS region to deploy into."
  type        = string
  default     = "us-east-1"
}

variable "instance_type" {
  description = "Graviton (arm64) EC2 size. t4g.large (2 vCPU, 8 GB) runs the whole stack; the images are built for arm64, as on an Apple-silicon Mac."
  type        = string
  default     = "t4g.large"

  validation {
    condition     = can(regex("^[a-z]+[0-9]+g[a-z]*\\.", var.instance_type))
    error_message = "Use a Graviton (arm64) type such as t4g.large: the AMI and images are arm64."
  }
}

variable "root_volume_gb" {
  description = "Disk for Docker images (about 14 GB), build cache, Postgres and logs."
  type        = number
  default     = 60
}

variable "filinglens_env" {
  description = "Company list the server uses: full (50 companies) or dev (10)."
  type        = string
  default     = "full"

  validation {
    condition     = contains(["dev", "full"], var.filinglens_env)
    error_message = "filinglens_env must be dev or full."
  }
}

variable "alert_email" {
  description = "Where AWS Budgets sends cost alerts."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "monthly_budget_usd" {
  description = "Monthly AWS cost (USD) that triggers budget alerts. The server running all month costs about $58."
  type        = number
  default     = 60
}

variable "force_destroy_bucket" {
  description = "Let `terraform destroy` delete the bucket with its contents (filings, backups). Off by default."
  type        = bool
  default     = false
}

variable "backup_retention_days" {
  description = "Days the nightly database backups are kept in S3."
  type        = number
  default     = 14
}
