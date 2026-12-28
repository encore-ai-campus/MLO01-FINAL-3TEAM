provider "aws" {
  alias               = "global"
  region              = "us-east-1"
  allowed_account_ids = [var.account]
}
data "aws_acm_certificate" "origin" {
  domain   = "origin.${var.domain}"
  statuses = ["ISSUED"]
}
data "aws_acm_certificate" "edge" {
  provider = aws.global
  domain   = var.domain
  statuses = ["ISSUED"]
}
data "aws_lb" "web" { name = "vip-${var.environment}-alb" }
data "aws_lb_target_group" "web" { name = "vip-${var.environment}-web" }
resource "terraform_data" "secret" {
  input = sensitive(sha256("${uuid()}-${uuid()}"))
  lifecycle { ignore_changes = [input] }
}
resource "aws_lb_listener" "secure" {
  load_balancer_arn = data.aws_lb.web.arn
  protocol          = "HTTPS"
  port              = 443
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = data.aws_acm_certificate.origin.arn
  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      status_code  = "403"
    }
  }
}
resource "aws_lb_listener_rule" "origin" {
  listener_arn = aws_lb_listener.secure.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = data.aws_lb_target_group.web.arn
  }
  condition {
    host_header { values = ["origin.${var.domain}"] }
  }
  condition {
    http_header {
      http_header_name = "X-Vip-Origin"
      values           = [sensitive(terraform_data.secret.output)]
    }
  }
}
locals {
  policy_upload_path = "^/settings/policies/(manage|documents/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/revise)/$"
  policy_upload_type = "^multipart/form-data[ ]*;[ ]*boundary=[^; ]+$"
}

resource "aws_wafv2_web_acl" "edge" {
  provider = aws.global
  name     = "vip-${var.environment}-edge"
  scope    = "CLOUDFRONT"
  default_action {
    allow {}
  }
  rule {
    name     = "PerIp"
    priority = 1
    action {
      block {}
    }
    statement {
      rate_based_statement {
        limit              = 1500
        aggregate_key_type = "IP"
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = false
      metric_name                = "PerIp"
      sampled_requests_enabled   = false
    }
  }
  rule {
    name     = "Baseline"
    priority = 2
    override_action {
      none {}
    }
    statement {
      managed_rule_group_statement {
        name        = "AWSManagedRulesCommonRuleSet"
        vendor_name = "AWS"
        # Retain managed inspection. The next rule enforces the size label
        # outside the two multipart policy forms.
        dynamic "rule_action_override" {
          for_each = var.policy_upload_size_exception ? [1] : []
          content {
            name = "SizeRestrictions_BODY"
            action_to_use {
              count {}
            }
          }
        }
      }
    }
    visibility_config {
      cloudwatch_metrics_enabled = false
      metric_name                = "Baseline"
      sampled_requests_enabled   = false
    }
  }
  dynamic "rule" {
    for_each = var.policy_upload_size_exception ? [1] : []
    content {
      name     = "EnforceBodySizeOutsidePolicyUpload"
      priority = 3
      action {
        block {}
      }
      statement {
        and_statement {
          statement {
            label_match_statement {
              scope = "LABEL"
              key   = "awswaf:managed:aws:core-rule-set:SizeRestrictions_Body"
            }
          }
          statement {
            not_statement {
              statement {
                and_statement {
                  statement {
                    byte_match_statement {
                      field_to_match {
                        method {}
                      }
                      positional_constraint = "EXACTLY"
                      search_string         = "POST"
                      text_transformation {
                        priority = 0
                        type     = "NONE"
                      }
                    }
                  }
                  statement {
                    regex_match_statement {
                      field_to_match {
                        uri_path {}
                      }
                      regex_string = local.policy_upload_path
                      text_transformation {
                        priority = 0
                        type     = "NONE"
                      }
                    }
                  }
                  statement {
                    regex_match_statement {
                      field_to_match {
                        single_header {
                          name = "content-type"
                        }
                      }
                      regex_string = local.policy_upload_type
                      text_transformation {
                        priority = 0
                        type     = "LOWERCASE"
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
      visibility_config {
        cloudwatch_metrics_enabled = false
        metric_name                = "EnforceBodySizeOutsidePolicyUpload"
        sampled_requests_enabled   = false
      }
    }
  }
  visibility_config {
    cloudwatch_metrics_enabled = false
    metric_name                = "vip${var.environment}"
    sampled_requests_enabled   = false
  }
  tags = { Project = var.project }
}
resource "aws_cloudfront_distribution" "vip" {
  enabled             = true
  comment             = "V.I.P v4.4"
  aliases             = [var.domain, "www.${var.domain}"]
  web_acl_id          = aws_wafv2_web_acl.edge.arn
  wait_for_deployment = false
  origin {
    domain_name = "origin.${var.domain}"
    origin_id   = "vip-web"
    custom_header {
      name  = "X-Vip-Origin"
      value = sensitive(terraform_data.secret.output)
    }
    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }
  dynamic "ordered_cache_behavior" {
    for_each = local.login_assets
    content {
      path_pattern           = ordered_cache_behavior.value
      target_origin_id       = "vip-web"
      viewer_protocol_policy = "redirect-to-https"
      allowed_methods        = ["GET", "HEAD"]
      cached_methods         = ["GET", "HEAD"]
      compress               = true
      cache_policy_id        = local.caching_optimized
      function_association {
        event_type   = "viewer-request"
        function_arn = aws_cloudfront_function.viewer.arn
      }
    }
  }
  default_cache_behavior {
    function_association {
      event_type   = "viewer-request"
      function_arn = aws_cloudfront_function.viewer.arn
    }
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    target_origin_id         = "vip-web"
    viewer_protocol_policy   = "redirect-to-https"
    cache_policy_id          = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    origin_request_policy_id = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
  }
  restrictions {
    geo_restriction { restriction_type = "none" }
  }
  viewer_certificate {
    acm_certificate_arn      = data.aws_acm_certificate.edge.arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }
  depends_on = [aws_lb_listener_rule.origin]
}
output "domain" { value = aws_cloudfront_distribution.vip.domain_name }
output "resources" { value = [aws_cloudfront_distribution.vip.arn, aws_wafv2_web_acl.edge.arn] }
