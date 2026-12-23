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
