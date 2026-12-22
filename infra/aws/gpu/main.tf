locals {
  network = var.network
}
variable "gpu_type" {
  default = "g6.xlarge"
  validation {
    condition     = contains(["g4dn.xlarge", "g6.xlarge"], var.gpu_type)
    error_message = "Unexpected instance type."
  }
}
resource "aws_ebs_volume" "models" {
  lifecycle { prevent_destroy = true }
  availability_zone = "ap-northeast-2a"
  encrypted         = true
  size              = 25
  type              = "gp3"
  tags              = { Name = "vip-${var.environment}-models" }
}
resource "aws_instance" "gpu" {
  # A stopped EC2 loses its temporary public IP. Never replace the GPU host for this.
  lifecycle {
    prevent_destroy = true
    ignore_changes  = [associate_public_ip_address]
  }
  ami                                  = var.ami_id
  instance_type                        = var.gpu_type
  subnet_id                            = local.network.subnet
  vpc_security_group_ids               = [local.network.sg]
  iam_instance_profile                 = local.network.profile
  associate_public_ip_address          = true
  instance_initiated_shutdown_behavior = "stop"
  root_block_device {
    volume_type = "gp3"
    volume_size = 75
    encrypted   = true
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  user_data = <<-INIT
    #!/bin/bash
    set -eu
    shutdown -h +45
    dev=/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${replace(aws_ebs_volume.models.id, "-", "")}
    for i in $(seq 1 120); do [ -b "$dev" ] && break; sleep 2; done
    [ -b "$dev" ]
    if ! blkid "$dev"; then mkfs.ext4 -L vipmodels "$dev"; fi
    mkdir -p /srv/models
    echo "UUID=$(blkid -s UUID -o value "$dev") /srv/models ext4 defaults,nofail 0 2" >> /etc/fstab
    mount /srv/models
  INIT
  tags      = { Name = "vip-${var.environment}-gpu" }
}
resource "aws_volume_attachment" "cache" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.models.id
  instance_id = aws_instance.gpu.id
}
output "id" { value = aws_instance.gpu.id }
