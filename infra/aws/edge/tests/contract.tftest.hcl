mock_provider "aws" {}
mock_provider "aws" { alias = "global" }

override_data {
  target = data.aws_lb.web
  values = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:000000000000:loadbalancer/app/example/0000000000000000" }
}
override_data {
  target = data.aws_lb_target_group.web
  values = { arn = "arn:aws:elasticloadbalancing:ap-northeast-2:000000000000:targetgroup/example/0000000000000000" }
}
run "viewer_domain" {
  command = plan
  assert {
    condition     = strcontains(aws_cloudfront_function.viewer.code, "'www.${var.domain}'") && strcontains(aws_cloudfront_function.viewer.code, "statusCode: 403")
    error_message = "Unapproved hosts must be rejected."
  }
}
run "reject_injection" {
  command = plan
  variables { domain = "app.example.com' || true || '" }
  expect_failures = [var.domain]
}
override_data {
  target = data.aws_acm_certificate.origin
  values = { arn = "arn:aws:acm:ap-northeast-2:000000000000:certificate/00000000-0000-0000-0000-000000000000" }
}
override_data {
  target = data.aws_acm_certificate.edge
  values = { arn = "arn:aws:acm:us-east-1:000000000000:certificate/00000000-0000-0000-0000-000000000000" }
}

run "static_only" {
  command = plan
  assert {
    condition = (
      length(aws_cloudfront_distribution.vip.ordered_cache_behavior) == 4 &&
      alltrue([for b in aws_cloudfront_distribution.vip.ordered_cache_behavior :
        contains(["/static/accounts/login.????????????.css", "/static/accounts/login.????????????.js", "/static/shared/legacy.????????????.js", "/static/shared/vip-logo.????????????.webp"], b.path_pattern) &&
        toset(b.allowed_methods) == toset(["GET", "HEAD"]) &&
        length(b.function_association) == 1 &&
        b.origin_request_policy_id == null &&
        b.cache_policy_id == "658327ea-f89d-4fab-a63d-7e88639e58f6"
      ]) &&
      aws_cloudfront_distribution.vip.default_cache_behavior[0].cache_policy_id == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    )
    error_message = "Cache only the four anonymous login assets and keep the viewer host check."
  }
}

run "keep_managed_body_limit_by_default" {
  command = plan
  assert {
    condition = (
      length(aws_wafv2_web_acl.edge.rule) == 2 &&
      alltrue([for rule in aws_wafv2_web_acl.edge.rule :
      try(length(rule.statement[0].managed_rule_group_statement[0].rule_action_override), 0) == 0])
    )
    error_message = "The existing managed size restriction must remain in effect by default."
  }
}

run "restrict_policy_upload_exception" {
  variables { policy_upload_size_exception = true }
  command = plan
  assert {
    condition = (
      length(aws_wafv2_web_acl.edge.rule) == 3 &&
      alltrue([for rule in aws_wafv2_web_acl.edge.rule : length(rule.action) == 0 ? true : length(rule.action[0].block) == 1]) &&
      can(regex(local.policy_upload_path, "/settings/policies/manage/")) &&
      can(regex(local.policy_upload_path, "/settings/policies/documents/00000000-0000-0000-0000-000000000000/revise/")) &&
      alltrue([for path in ["/settings/policies/", "/settings/policies/manage/extra", "/settings/policies/documents/not-an-id/revise/", "/settings/policies/documents/00000000-0000-0000-0000-000000000000/delete/", "/api/policies/answer"] : !can(regex(local.policy_upload_path, path))]) &&
      can(regex(local.policy_upload_type, "multipart/form-data; boundary=example")) &&
      !can(regex(local.policy_upload_type, "multipart/form-data")) &&
      !can(regex(local.policy_upload_type, "application/json"))
    )
    error_message = "Keep enforcement and restrict the exception to policy upload forms."
  }
}
