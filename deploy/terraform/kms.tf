# One key for Kubernetes secrets, container images and logs.
resource "aws_kms_key" "main" {
  description         = "${var.name}: secrets, images, logs"
  enable_key_rotation = true
  policy              = data.aws_iam_policy_document.kms.json
}

data "aws_iam_policy_document" "kms" {
  # In a key policy "*" means this one key, and the account statement is the AWS default that keeps the key manageable.
  #checkov:skip=CKV_AWS_109:key policy, "*" is only this key
  #checkov:skip=CKV_AWS_111:key policy, "*" is only this key
  #checkov:skip=CKV_AWS_356:key policy, "*" is only this key
  # Without this statement nobody, including administrators, could manage the key. Access is then given by IAM.
  statement {
    sid       = "AccountAdministration"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${local.account}:root"]
    }
  }
  statement {
    sid       = "CloudWatchLogs"
    actions   = ["kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:DescribeKey"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:${local.partition}:logs:${var.region}:${local.account}:log-group:*"]
    }
  }
}
