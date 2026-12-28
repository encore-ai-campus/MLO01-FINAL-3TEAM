provider "aws" {
  alias               = "edge"
  region              = "us-east-1"
  allowed_account_ids = [var.account]
}
resource "aws_acm_certificate" "edge" {
  provider                  = aws.edge
  domain_name               = var.domain
  subject_alternative_names = ["www.${var.domain}"]
  validation_method         = "DNS"
  tags                      = { Project = var.project }
  lifecycle { create_before_destroy = true }
}
resource "aws_acm_certificate" "origin" {
  domain_name       = "origin.${var.domain}"
  validation_method = "DNS"
  lifecycle { create_before_destroy = true }
}
output "validation" {
  value = [for r in concat(tolist(aws_acm_certificate.edge.domain_validation_options), tolist(aws_acm_certificate.origin.domain_validation_options)) : [r.resource_record_name, r.resource_record_value]]
}
