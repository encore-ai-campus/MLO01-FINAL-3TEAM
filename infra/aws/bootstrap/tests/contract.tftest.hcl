mock_provider "aws" {}

run "trust_develop_only" {
  command = plan
  assert {
    condition     = local.subject == var.github_subject
    error_message = "Unexpected identity."
  }
}
run "reject_wildcard" {
  command = plan
  variables { github_subject = "repo:*/example" }
  expect_failures = [var.github_subject]
}
