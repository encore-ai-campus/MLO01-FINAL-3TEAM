# Keep the start schedule dormant until an authenticated inference request from
# the on-premises network and the cold-start service test have succeeded.
variable "onprem_gpu_verified" {
  type        = bool
  description = "Set only after validating the on-premises GPU path and boot service."
}
resource "aws_scheduler_schedule_group" "gpu" {
  name = "vip-${var.environment}-ticket-gpu"
}
resource "aws_iam_role" "scheduler" {
  name = "vip-${var.environment}-ticket-gpu-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account }
        ArnEquals    = { "aws:SourceArn" = aws_scheduler_schedule_group.gpu.arn }
      }
    }]
  })
}
resource "aws_iam_role_policy" "schedule" {
  role = aws_iam_role.scheduler.id
  name = "control-one-gpu"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ec2:StartInstances", "ec2:StopInstances"]
      Resource = aws_instance.gpu.arn
    }]
  })
}
# Keep the existing Terraform state address when expanding the schedule to all days.
resource "aws_scheduler_schedule" "weekday" {
  for_each = {
    start = { hour = 9, api = "startInstances", attempts = 1 }
    stop  = { hour = 18, api = "stopInstances", attempts = 3 }
  }
  name                         = "vip-${var.environment}-ticket-gpu-${each.key}"
  group_name                   = aws_scheduler_schedule_group.gpu.name
  schedule_expression          = "cron(0 ${each.value.hour} * * ? *)"
  schedule_expression_timezone = "Asia/Seoul"
  state                        = each.key == "stop" || var.onprem_gpu_verified ? "ENABLED" : "DISABLED"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ec2:${each.value.api}"
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ InstanceIds = [aws_instance.gpu.id] })
    retry_policy {
      maximum_event_age_in_seconds = 300
      maximum_retry_attempts       = each.value.attempts
    }
  }
  depends_on = [aws_iam_role_policy.schedule]
}
