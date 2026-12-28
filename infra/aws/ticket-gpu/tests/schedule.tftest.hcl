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
    condition = length(aws_scheduler_schedule.weekday) == 2 && alltrue([
      for key, hour in { start = 9, stop = 18 } :
      aws_scheduler_schedule.weekday[key].state == "ENABLED" &&
      aws_scheduler_schedule.weekday[key].schedule_expression_timezone == "Asia/Seoul" &&
      aws_scheduler_schedule.weekday[key].schedule_expression == "cron(0 ${hour} * * ? *)"
    ])
    error_message = "GPU schedules must run every day at 09:00 and 18:00 Seoul time."
  }
  assert {
    condition     = aws_instance.gpu.instance_type == "g4dn.xlarge" && aws_instance.gpu.root_block_device[0].encrypted && aws_instance.gpu.root_block_device[0].volume_size == 100
    error_message = "Ticket GPU contract drift."
  }
}
