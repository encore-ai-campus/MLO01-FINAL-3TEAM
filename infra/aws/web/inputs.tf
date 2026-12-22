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

variable "ami_id" {
  type     = string
  nullable = false
  validation {
    condition     = can(regex("^ami-[a-f0-9]{17}$", var.ami_id))
    error_message = "Use a reviewed, region-specific AMI ID."
  }
}

variable "vpc_cidr" {
  type     = string
  nullable = false
  validation {
    condition     = can(cidrnetmask(var.vpc_cidr)) && endswith(var.vpc_cidr, "/16") && can(regex("^(10[.]|172[.](1[6-9]|2[0-9]|3[01])[.]|192[.]168[.])", var.vpc_cidr)) && try(cidrhost(var.vpc_cidr, 0) == split("/", var.vpc_cidr)[0], false)
    error_message = "Expected a canonical private IPv4 /16."
  }
}
variable "subnet_cidrs" {
  type     = object({ a = string, c = string })
  nullable = false
  validation {
    condition = var.subnet_cidrs.a != var.subnet_cidrs.c && alltrue([for subnet in values(var.subnet_cidrs) : try(
      endswith(subnet, "/24") && cidrhost(subnet, 0) == split("/", subnet)[0] &&
    cidrhost(format("%s/16", split("/", subnet)[0]), 0) == cidrhost(var.vpc_cidr, 0), false)])
    error_message = "Use two different canonical /24 networks inside the web VPC."
  }
}
