mock_provider "aws" {}
run "guarded_start" {
  command = plan
  assert {
    condition     = aws_scheduler_schedule.weekday["start"].state == "DISABLED" && aws_scheduler_schedule.weekday["stop"].state == "ENABLED"
    error_message = "Setup must never disable the stop schedule."
  }
}
run "production" {
  command = plan
  variables { onprem_gpu_verified = true }
  assert {
    condition     = alltrue([for k, s in aws_scheduler_schedule.weekday : s.state == "ENABLED" && s.schedule_expression_timezone == "Asia/Seoul" && s.schedule_expression == (k == "start" ? "cron(0 13 ? * MON-FRI *)" : "cron(0 18 ? * MON-FRI *)")])
    error_message = "Unexpected schedule."
  }
  assert {
    condition     = aws_instance.gpu.instance_type == "g4dn.xlarge" && aws_instance.gpu.root_block_device[0].encrypted && aws_instance.gpu.root_block_device[0].volume_size == 100
    error_message = "Ticket GPU contract drift."
  }
}
