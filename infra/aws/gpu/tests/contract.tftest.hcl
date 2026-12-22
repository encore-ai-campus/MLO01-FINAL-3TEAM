mock_provider "aws" {}

run "schedules_disabled" {
  command = plan
  assert {
    condition     = alltrue([for job in aws_scheduler_schedule.weekday : job.state == "DISABLED"])
    error_message = "Unverified GPU schedules must be disabled."
  }
}
run "schedules_enabled" {
  command = plan
  variables { onprem_gpu_verified = true }
  assert {
    condition     = length(aws_scheduler_schedule.weekday) == 2 && alltrue([for job in aws_scheduler_schedule.weekday : job.state == "ENABLED" && job.schedule_expression_timezone == "Asia/Seoul"])
    error_message = "Both schedules must run in Seoul time."
  }
}
run "reject_mismatched_profile" {
  command = plan
  variables { environment = "different" }
  expect_failures = [var.network]
}
