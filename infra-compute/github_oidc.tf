# ============================================================
# GITHUB ACTIONS KEYLESS OIDC (Zero Static AWS Keys in CI/CD)
# ============================================================

variable "github_repo" {
  description = "GitHub repository (owner/repo) allowed to assume the CI/CD OIDC role"
  type        = string
  default     = "harshitagrawal01/MoSPI-APIx"
}

data "aws_caller_identity" "current" {}

# 1. Register GitHub Actions as a trusted OIDC Identity Provider in AWS IAM
resource "aws_iam_openid_connect_provider" "github_actions" {
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [
    "6938fd4d98bab03faadb97b34396831e3780aea1",
    "1c58a3a8518e8759bf075b76b750d4f2df264fcd"
  ]
}

# 2. IAM Role assumed by GitHub Actions Jobs 3 (ECR Push) & 4 (Rejected PR Status Sync)
resource "aws_iam_role" "github_oidc_role" {
  name = "mospi-github-oidc-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Federated = aws_iam_openid_connect_provider.github_actions.arn
        }
        Action = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          }
          StringLike = {
            "token.actions.githubusercontent.com:sub" = "repo:${var.github_repo}:*"
          }
        }
      }
    ]
  })
}

# 3. Least-Privilege Policy: ONLY push to apix-scraper-worker ECR & write rejected status.json
resource "aws_iam_role_policy" "github_oidc_policy" {
  name = "mospi-github-oidc-least-privilege"
  role = aws_iam_role.github_oidc_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "AllowECRAuthToken"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Sid    = "AllowECRPushToApixWorkerOnly"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:BatchGetImage",
          "ecr:CompleteLayerUpload",
          "ecr:GetDownloadUrlForLayer",
          "ecr:InitiateLayerUpload",
          "ecr:PutImage",
          "ecr:UploadLayerPart"
        ]
        Resource = "arn:aws:ecr:ap-south-1:${data.aws_caller_identity.current.account_id}:repository/apix-scraper-worker"
      },
      {
        Sid      = "AllowWriteRejectedPatchStatusJsonOnly"
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "arn:aws:s3:::${data.terraform_remote_state.core.outputs.data_lake_bucket_name}/code-patches/*/status.json"
      }
    ]
  })
}

output "github_oidc_role_arn" {
  value = aws_iam_role.github_oidc_role.arn
}
