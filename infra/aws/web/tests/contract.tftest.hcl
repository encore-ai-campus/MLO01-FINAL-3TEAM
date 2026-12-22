mock_provider "aws" {}
mock_provider "aws" { alias = "edge" }

run "proxy_stays_closed" {
  command = plan
  assert {
    condition     = strcontains(aws_instance.proxy["a"].user_data, "return 503") && strcontains(aws_instance.proxy["c"].user_data, "origin.${var.domain}")
    error_message = "User data must preserve the maintenance response and certificate subject."
  }
}
run "reject_bad_domain" {
  command = plan
  variables { domain = "example.com;exit" }
  expect_failures = [var.domain]
}
run "reject_identical_subnets" {
  command = plan
  variables { subnet_cidrs = { a = "10.222.1.0/24", c = "10.222.1.0/24" } }
  expect_failures = [var.subnet_cidrs]
}
