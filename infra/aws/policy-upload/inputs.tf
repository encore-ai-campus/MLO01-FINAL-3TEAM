variable "account" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account))
    error_message = "Expected the approved AWS account ID."
  }
}

variable "environment" {
  type    = string
  default = "v44"
  validation {
    condition     = can(regex("^[a-z][a-z0-9]{0,14}$", var.environment))
    error_message = "Use a short environment suffix."
  }
}

variable "project" {
  type    = string
  default = "vip"
}

variable "web_role" {
  type        = string
  description = "Existing dedicated web workload role. Empty provisions the policy without granting access."
  default     = ""
  validation {
    condition     = var.web_role == "" || can(regex("^[[:alnum:]_+=,.@-]{1,64}$", var.web_role))
    error_message = "Use an IAM role name."
  }
}
