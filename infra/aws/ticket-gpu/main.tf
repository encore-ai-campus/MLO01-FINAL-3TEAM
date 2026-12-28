# Separate state, lifecycle and scheduler from the Gemma instance.
resource "aws_instance" "gpu" {
  lifecycle {
    prevent_destroy = true
    ignore_changes  = [associate_public_ip_address]
  }
  ami                                  = var.ami_id
  instance_type                        = "g4dn.xlarge"
  subnet_id                            = var.network.subnet
  vpc_security_group_ids               = [var.network.sg]
  iam_instance_profile                 = var.network.profile
  associate_public_ip_address          = true
  instance_initiated_shutdown_behavior = "stop"
  root_block_device {
    volume_type = "gp3"
    volume_size = 100
    encrypted   = true
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  user_data = <<-INIT
    #!/bin/bash
    set -eu
    install -d -m 0755 /opt/vip-ticket
    cat >/etc/systemd/system/vip-ticket-stop.timer <<'TIMER'
    [Unit]
    Description=Stop dedicated ticket GPU at 18 KST
    [Timer]
    OnCalendar=Mon..Fri *-*-* 18:00:00 Asia/Seoul
    AccuracySec=1s
    [Install]
    WantedBy=timers.target
    TIMER
    cat >/etc/systemd/system/vip-ticket-stop.service <<'SERVICE'
    [Service]
    Type=oneshot
    ExecStart=/usr/bin/systemctl --no-block poweroff
    SERVICE
    systemctl daemon-reload
    systemctl enable --now vip-ticket-stop.timer
  INIT
  tags      = { Name = "vip-${var.environment}-ticket-gpu" }
}
output "id" { value = aws_instance.gpu.id }
