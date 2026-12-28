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

variable "domain" {
  type        = string
  nullable    = false
  description = "Public DNS apex. Also used in viewer JS and the origin TLS subject."
  validation {
    condition     = length(var.domain) <= 57 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?[.])+[a-z]{2,63}$", var.domain))
    error_message = "Expected a lowercase DNS name that fits an origin certificate CN."
  }
}

variable "policy_upload_size_exception" {
  type        = bool
  default     = false
  nullable    = false
  description = "Enable only on a CloudFront plan supporting WAF string, label and regex statements. Does not change billing."
}
