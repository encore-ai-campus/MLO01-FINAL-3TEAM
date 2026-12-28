resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

locals {
  subject = var.github_subject
  state   = "arn:aws:s3:::${var.bucket}"
}
resource "aws_iam_role" "verify" {
  name        = "vip-${var.environment}-github-verify"
  description = "GitHub develop OIDC verification and infra inventory only"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Condition = { StringEquals = {
        "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        "token.actions.githubusercontent.com:sub" = "${local.subject}:ref:refs/heads/develop"
      } }
    }]
  })
}
resource "aws_iam_role_policy" "verify" {
  role = aws_iam_role.verify.id
  name = "verify-${var.environment}"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetBucketVersioning", "s3:GetBucketPublicAccessBlock", "s3:GetEncryptionConfiguration"], Resource = local.state },
      { Effect = "Allow", Action = ["ec2:DescribeAvailabilityZones", "ec2:DescribeInstanceTypeOfferings"], Resource = "*" }
    ]
  })
}
