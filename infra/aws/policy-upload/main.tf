locals {
  name   = "vip-${var.environment}-policy-inbox"
  prefix = "policy-inbox/"
}

resource "aws_s3_bucket" "inbox" {
  bucket_prefix = "${local.name}-"
  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "private" {
  bucket                  = aws_s3_bucket.inbox.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "owner" {
  bucket = aws_s3_bucket.inbox.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "encryption" {
  bucket = aws_s3_bucket.inbox.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_policy" "https" {
  bucket     = aws_s3_bucket.inbox.id
  depends_on = [aws_s3_bucket_public_access_block.private]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.inbox.arn, "${aws_s3_bucket.inbox.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

resource "aws_s3_bucket_cors_configuration" "browser" {
  bucket = aws_s3_bucket.inbox.id
  cors_rule {
    allowed_methods = ["POST"]
    allowed_origins = ["https://ticats.xyz"]
    allowed_headers = ["Content-Type"]
    max_age_seconds = 300
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "cleanup" {
  bucket = aws_s3_bucket.inbox.id
  rule {
    id     = "expire-abandoned-policy-files"
    status = "Enabled"
    filter {
      prefix = local.prefix
    }
    expiration {
      days = 1
    }
  }
}

resource "aws_iam_policy" "web" {
  name = local.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"]
      Resource = "${aws_s3_bucket.inbox.arn}/${local.prefix}*"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "web" {
  count      = var.web_role == "" ? 0 : 1
  role       = var.web_role
  policy_arn = aws_iam_policy.web.arn
}

output "bucket_name" {
  value = aws_s3_bucket.inbox.id
}
