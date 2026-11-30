# Common Trust Policy: Sirf AWS ECS Tasks hi in roles ko assume (use) kar sakte hain
data "aws_iam_policy_document" "ecs_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# ==========================================
# 1. ECS EXECUTION ROLE (Image Pull + Logs + Secrets)
# ==========================================
resource "aws_iam_role" "ecs_execution_role" {
  name               = "mospi-ecs-execution-role"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume_role.json
}

# AWS ki built-in policy: ECR se image pull aur CloudWatch logs ke liye
resource "aws_iam_role_policy_attachment" "ecs_execution_base" {
  role       = aws_iam_role.ecs_execution_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# Secrets Manager se sirf 'mospi/*' wale secrets padhne ki permission
resource "aws_iam_role_policy" "ecs_execution_secrets" {
  name = "mospi-read-secrets"
  role = aws_iam_role.ecs_execution_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = "arn:aws:secretsmanager:ap-south-1:${data.aws_caller_identity.current.account_id}:secret:mospi/*"
      }
    ]
  })
}

# ==========================================
# 2. ECS TASK ROLE (Container ke andar ke code ke liye)
# ==========================================
resource "aws_iam_role" "ecs_task_role" {
  name               = "mospi-ecs-task-role"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume_role.json
}

# S3 Data Lake access + status.json par explicit DENY lock
resource "aws_iam_role_policy" "ecs_task_s3" {
  name = "mospi-s3-data-access"
  role = aws_iam_role.ecs_task_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "AllowDataLakeReadWrite"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:ListBucket"
        ]
        Resource = [
          aws_s3_bucket.data_lake.arn,
          "${aws_s3_bucket.data_lake.arn}/*"
        ]
      },
      {
        Sid      = "DenyStatusJsonTampering"
        Effect   = "Deny"
        Action   = ["s3:PutObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.data_lake.arn}/*/status.json"
      }
    ]
  })
}