variable "account" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account))
    error_message = "Expected the approved AWS account ID."
  }
}
variable "bucket" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$", var.bucket))
    error_message = "Use the approved state bucket name, without a URI or path."
  }
}
variable "environment" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{0,14}$", var.environment))
    error_message = "Expected a short environment suffix."
  }
}
variable "project" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,64}$", var.project))
    error_message = "Expected the project tag."
  }
}

variable "github_subject" {
  type        = string
  nullable    = false
  description = "Immutable GitHub OIDC repo subject prefix only. The develop ref is fixed."
  validation {
    condition     = can(regex("^repo:[a-zA-Z0-9-]+@[0-9]+/[a-zA-Z0-9_.-]+@[0-9]+$", var.github_subject))
    error_message = "Expected repo:owner@owner_id/repo@repo_id without wildcards."
  }
}
