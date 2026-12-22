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

variable "ami_id" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^ami-[a-f0-9]{17}$", var.ami_id))
    error_message = "Use a reviewed, region-specific AMI ID."
  }
}

variable "network" {
  type        = object({ subnet = string, sg = string, profile = string })
  nullable    = false
  description = "gpu_network from the matching web stack, supplied out of band."
  validation {
    condition     = can(regex("^subnet-[a-f0-9]{17}$", var.network.subnet)) && can(regex("^sg-[a-f0-9]{17}$", var.network.sg)) && var.network.profile == "vip-${var.environment}-gpu-ssm"
    error_message = "Check the web stack subnet, security group and GPU instance profile."
  }
}
