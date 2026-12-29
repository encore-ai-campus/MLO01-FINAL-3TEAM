mock_provider "aws" {}

run "private_inbox" {
  command = plan
  assert {
    condition = (
      length(aws_iam_role_policy_attachment.web) == 0 &&
      !aws_s3_bucket.inbox.force_destroy &&
      aws_s3_bucket_public_access_block.private.block_public_acls &&
      aws_s3_bucket_public_access_block.private.ignore_public_acls &&
      aws_s3_bucket_public_access_block.private.block_public_policy &&
      aws_s3_bucket_public_access_block.private.restrict_public_buckets &&
      one(aws_s3_bucket_ownership_controls.owner.rule).object_ownership == "BucketOwnerEnforced" &&
      one(aws_s3_bucket_lifecycle_configuration.cleanup.rule[0].expiration).days == 1 &&
      one(aws_s3_bucket_lifecycle_configuration.cleanup.rule[0].filter).prefix == "policy-inbox/"
    )
    error_message = "Bucket must be private, short lived, and have no default grantee."
  }
  assert {
    condition = (
      one(one(aws_s3_bucket_cors_configuration.browser.cors_rule).allowed_origins) == "https://ticats.xyz" &&
      one(one(aws_s3_bucket_cors_configuration.browser.cors_rule).allowed_methods) == "POST"
    )
    error_message = "Allow only the knowledge form origin and POST."
  }
}
