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
    condition = length(aws_scheduler_schedule.weekday) == 2 && alltrue([
      for key, hour in { start = 9, stop = 18 } :
      aws_scheduler_schedule.weekday[key].state == "ENABLED" &&
      aws_scheduler_schedule.weekday[key].schedule_expression_timezone == "Asia/Seoul" &&
      aws_scheduler_schedule.weekday[key].schedule_expression == "cron(0 ${hour} * * ? *)"
    ])
    error_message = "GPU schedules must run every day at 09:00 and 18:00 Seoul time."
  }
}
run "reject_mismatched_profile" {
  command = plan
  variables { environment = "different" }
  expect_failures = [var.network]
}
