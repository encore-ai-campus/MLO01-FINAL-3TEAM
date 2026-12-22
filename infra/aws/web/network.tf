data "aws_ec2_managed_prefix_list" "cloudfront" {
  name = "com.amazonaws.global.cloudfront.origin-facing"
}
locals {
  zones = var.subnet_cidrs
}
resource "aws_vpc" "vip" {
  cidr_block           = var.vpc_cidr
  enable_dns_hostnames = true
  enable_dns_support   = true
  tags                 = { Name = "vip-${var.environment}" }
}
resource "aws_internet_gateway" "vip" {
  vpc_id = aws_vpc.vip.id
}
resource "aws_subnet" "public" {
  for_each          = local.zones
  vpc_id            = aws_vpc.vip.id
  availability_zone = "ap-northeast-2${each.key}"
  cidr_block        = each.value
  tags              = { Name = "vip-${var.environment}-public-${each.key}" }
}
resource "aws_route_table" "public" {
  vpc_id = aws_vpc.vip.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.vip.id
  }
}
resource "aws_route_table_association" "public" {
  for_each       = local.zones
  subnet_id      = aws_subnet.public[each.key].id
  route_table_id = aws_route_table.public.id
}
resource "aws_security_group" "sg" {
  for_each = toset(["edge", "web", "gpu"])
  name     = "vip-${var.environment}-${each.key}"
  vpc_id   = aws_vpc.vip.id
}
resource "aws_vpc_security_group_ingress_rule" "cloudfront" {
  security_group_id = aws_security_group.sg["edge"].id
  prefix_list_id    = data.aws_ec2_managed_prefix_list.cloudfront.id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}
resource "aws_vpc_security_group_egress_rule" "alb" {
  security_group_id            = aws_security_group.sg["edge"].id
  referenced_security_group_id = aws_security_group.sg["web"].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}
resource "aws_vpc_security_group_ingress_rule" "nginx" {
  security_group_id            = aws_security_group.sg["web"].id
  referenced_security_group_id = aws_security_group.sg["edge"].id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
}
resource "aws_vpc_security_group_egress_rule" "hosts" {
  for_each = {
    web-http  = ["web", "tcp", 80, 80]
    web-https = ["web", "tcp", 443, 443]
    web-vpn   = ["web", "udp", 1, 65535]
    gpu-http  = ["gpu", "tcp", 80, 80]
    gpu-https = ["gpu", "tcp", 443, 443]
    gpu-vpn   = ["gpu", "udp", 1, 65535]
  }
  security_group_id = aws_security_group.sg[each.value[0]].id
  ip_protocol       = each.value[1]
  from_port         = tonumber(each.value[2])
  to_port           = tonumber(each.value[3])
  cidr_ipv4         = "0.0.0.0/0"
}
resource "aws_iam_role" "host" {
  for_each = toset(["web", "gpu"])
  name     = "vip-${var.environment}-${each.key}-ssm"
  assume_role_policy = jsonencode({
    Version = "2012-10-17", Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" } }]
  })
}
resource "aws_iam_role_policy_attachment" "ssm" {
  for_each   = aws_iam_role.host
  role       = each.value.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}
resource "aws_iam_instance_profile" "host" {
  for_each = aws_iam_role.host
  role     = each.value.name
  name     = each.value.name
}
resource "aws_lb_target_group" "proxy" {
  name     = "vip-${var.environment}-web"
  port     = 443
  protocol = "HTTPS"
  vpc_id   = aws_vpc.vip.id
  health_check {
    path                = "/readyz"
    protocol            = "HTTPS"
    matcher             = "200"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 15
    timeout             = 5
  }
}
output "gpu_network" {
  value = {
    subnet  = aws_subnet.public["a"].id
    sg      = aws_security_group.sg["gpu"].id
    profile = aws_iam_instance_profile.host["gpu"].name
  }
}
