resource "aws_instance" "proxy" {
  for_each                    = local.zones
  ami                         = var.ami_id
  instance_type               = "t3.small"
  subnet_id                   = aws_subnet.public[each.key].id
  vpc_security_group_ids      = [aws_security_group.sg["web"].id]
  iam_instance_profile        = aws_iam_instance_profile.host["web"].name
  associate_public_ip_address = true
  root_block_device {
    encrypted   = true
    volume_size = 20
    volume_type = "gp3"
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  credit_specification { cpu_credits = "standard" }
  user_data = templatefile("${path.module}/proxy.sh.tftpl", { domain = var.domain })
  tags      = { Name = "vip-${var.environment}-proxy-${each.key}" }
}
resource "aws_lb" "web" {
  name                       = "vip-${var.environment}-alb"
  subnets                    = [for s in aws_subnet.public : s.id]
  security_groups            = [aws_security_group.sg["edge"].id]
  drop_invalid_header_fields = true
  idle_timeout               = 120
}
resource "aws_lb_target_group_attachment" "proxy" {
  for_each         = aws_instance.proxy
  target_group_arn = aws_lb_target_group.proxy.arn
  target_id        = each.value.id
}
output "alb" { value = aws_lb.web.dns_name }
output "proxies" { value = [for p in aws_instance.proxy : p.id] }
