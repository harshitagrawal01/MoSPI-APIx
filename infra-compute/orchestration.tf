# ============================================================
# 1. VARIABLES (5G Phone IPs — Baad mein 4 phones yahan comma laga kar add kar dena!)
# ============================================================

variable "phone_ips" {
  description = "Comma-separated Tailscale Exit Node IPs of team 5G phones"
  type        = string
  default     = "100.64.0.10,100.64.0.11,100.64.0.12"
}

# ============================================================
# 2. AWS SNS TOPIC (Email / Telegram Alerts Ke Liye)
# ============================================================

resource "aws_sns_topic" "apix_alerts" {
  name = "mospi-apix-alerts"
}

# ============================================================
# 3. HELPER LAMBDA (Phone Allocator + S3 Audit & Alert)
# ============================================================

data "archive_file" "lambda_helper_zip" {
  type        = "zip"
  source_file = "${path.module}/lambda_helper.py"
  output_path = "${path.module}/lambda_helper.zip"
}

resource "aws_iam_role" "lambda_helper_role" {
  name = "mospi-apix-helper-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "lambda_helper_policy" {
  name = "mospi-apix-helper-lambda-policy"
  role = aws_iam_role.lambda_helper_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:ListBucket"]
        Resource = [
          "arn:aws:s3:::${data.terraform_remote_state.core.outputs.data_lake_bucket_name}",
          "arn:aws:s3:::${data.terraform_remote_state.core.outputs.data_lake_bucket_name}/*"
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["sns:Publish"]
        Resource = aws_sns_topic.apix_alerts.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:*:*:*"
      }
    ]
  })
}

resource "aws_lambda_function" "orchestrator_helper" {
  function_name    = "mospi-apix-orchestrator-helper"
  filename         = data.archive_file.lambda_helper_zip.output_path
  source_code_hash = data.archive_file.lambda_helper_zip.output_base64sha256
  role             = aws_iam_role.lambda_helper_role.arn
  handler          = "lambda_helper.lambda_handler"
  runtime          = "python3.11"
  timeout          = 60

  environment {
    variables = {
      S3_BUCKET_NAME = data.terraform_remote_state.core.outputs.data_lake_bucket_name
      SNS_TOPIC_ARN  = aws_sns_topic.apix_alerts.arn
      PHONE_IPS      = var.phone_ips
    }
  }
}

# ============================================================
# 4. AWS STEP FUNCTIONS (The 6-OTA Parallel/Auto-Gear Manager)
# ============================================================

resource "aws_iam_role" "step_functions_role" {
  name = "mospi-apix-step-functions-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "states.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "step_functions_policy" {
  name = "mospi-apix-step-functions-policy"
  role = aws_iam_role.step_functions_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Allow Step Functions to invoke our Helper Lambda
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.orchestrator_helper.arn
      },
      {
        # Allow Step Functions to run & monitor Fargate Tasks
        Effect   = "Allow"
        Action   = ["ecs:RunTask", "ecs:StopTask", "ecs:DescribeTasks"]
        Resource = "*"
      },
      {
        # CRITICAL: Allow Step Functions to pass Execution & Task Roles to Fargate
        Effect = "Allow"
        Action = ["iam:PassRole"]
        Resource = [
          data.terraform_remote_state.core.outputs.ecs_execution_role_arn,
          data.terraform_remote_state.core.outputs.ecs_task_role_arn
        ]
      },
      {
        # CRITICAL: Required by Step Functions 'ecs:runTask.sync' to wait for Task completion
        Effect   = "Allow"
        Action   = ["events:PutTargets", "events:PutRule", "events:DescribeRule"]
        Resource = "*"
      }
    ]
  })
}

resource "aws_sfn_state_machine" "apix_orchestrator" {
  name     = "mospi-apix-orchestrator"
  role_arn = aws_iam_role.step_functions_role.arn

  definition = jsonencode({
    Comment = "MoSPI APIx Nightly 6-OTA Airfare Orchestrator"
    StartAt = "AllocatePhones"
    States = {
      # STEP 1: Call Helper Lambda to allocate 5G phones & set max_concurrency
      AllocatePhones = {
        Type     = "Task"
        Resource = aws_lambda_function.orchestrator_helper.arn
        Next     = "RunAllOTAs"
      }

      # STEP 2: Map State running Fargate containers with dynamic concurrency & fault isolation
      RunAllOTAs = {
        Type               = "Map"
        ItemsPath          = "$.tasks"
        MaxConcurrencyPath = "$.max_concurrency"
        ResultPath         = "$.map_results"
        Next               = "AuditS3AndAlert"

        Iterator = {
          StartAt = "RunSingleOTATask"
          States = {
            RunSingleOTATask = {
              Type           = "Task"
              Resource       = "arn:aws:states:::ecs:runTask.sync"
              TimeoutSeconds = 9000 # 2.5 Hour ceiling
              ResultPath     = "$.task_result"

              Parameters = {
                Cluster        = aws_ecs_cluster.scraper_cluster.arn
                TaskDefinition = aws_ecs_task_definition.scraper_worker.family
                LaunchType     = "FARGATE"
                NetworkConfiguration = {
                  AwsvpcConfiguration = {
                    Subnets        = data.terraform_remote_state.core.outputs.public_subnet_ids
                    SecurityGroups = [data.terraform_remote_state.core.outputs.scraper_sg_id]
                    AssignPublicIp = "ENABLED"
                  }
                }
                Overrides = {
                  ContainerOverrides = [
                    {
                      Name = "tailscale-sidecar"
                      Environment = [
                        {
                          Name      = "TS_EXTRA_ARGS"
                          "Value.$" = "$.exit_node_arg"
                        }
                      ]
                    },
                    {
                      Name = "scraper-container"
                      Environment = [
                        {
                          Name      = "OTA"
                          "Value.$" = "$.ota"
                        },
                        {
                          Name      = "YG_ROUTES"
                          "Value.$" = "$.yg_routes"
                        },
                        {
                          Name      = "YG_WINDOWS"
                          "Value.$" = "$.yg_windows"
                        }
                      ]
                    }
                  ]
                }
              }

              # Retry ONLY on AWS ECS API throttling/capacity issues (never double-scrape on block!)
              Retry = [
                {
                  ErrorEquals     = ["ECS.AmazonECSException", "ECS.InvalidParameterException"]
                  IntervalSeconds = 15
                  MaxAttempts     = 2
                  BackoffRate     = 2.0
                }
              ]

              # Fault Isolation: If 1 OTA crashes, catch it so the other 5 OTAs keep running!
              Catch = [
                {
                  ErrorEquals = ["States.ALL"]
                  ResultPath  = "$.task_error"
                  Next        = "MarkOTACompleted"
                }
              ]
              Next = "MarkOTACompleted"
            }

            MarkOTACompleted = {
              Type = "Pass"
              Parameters = {
                "ota.$"      = "$.ota"
                "phone_ip.$" = "$.phone_ip"
              }
              End = true
            }
          }
        }
      }

      # STEP 3: Call Helper Lambda in 'audit' mode to verify S3 CSVs & send SNS Email Report
      AuditS3AndAlert = {
        Type     = "Task"
        Resource = aws_lambda_function.orchestrator_helper.arn
        Parameters = {
          action          = "audit"
          "run_date.$"    = "$.run_date"
          "map_results.$" = "$.map_results"
        }
        End = true
      }
    }
  })
}

# ============================================================
# 5. EVENTBRIDGE SCHEDULER (12:05 AM IST Nightly + 6:00 AM IST Watchdog)
# ============================================================

resource "aws_iam_role" "scheduler_role" {
  name = "mospi-apix-scheduler-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler_policy" {
  name = "mospi-apix-scheduler-policy"
  role = aws_iam_role.scheduler_role.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["states:StartExecution"]
        Resource = aws_sfn_state_machine.apix_orchestrator.arn
      },
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = aws_lambda_function.orchestrator_helper.arn
      }
    ]
  })
}

# Schedule 1: Roz Raat 12:05 AM IST par Step Functions start karo
resource "aws_scheduler_schedule" "nightly_scrape_1205am" {
  name       = "mospi-apix-nightly-1205am-ist"
  group_name = "default"
  state      = "DISABLED" # Paused during testing to save AWS credits!

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = "cron(5 0 * * ? *)"
  schedule_expression_timezone = "Asia/Kolkata"

  target {
    arn      = aws_sfn_state_machine.apix_orchestrator.arn
    role_arn = aws_iam_role.scheduler_role.arn
    input    = jsonencode({ action = "allocate" })
  }
}

# Schedule 2: Subah 6:00 AM IST Dead-Man's Switch (Audits S3 & sends alert if CSVs missing)
resource "aws_scheduler_schedule" "morning_watchdog_6am" {
  name       = "mospi-apix-morning-watchdog-6am-ist"
  group_name = "default"
  state      = "DISABLED" # Paused during testing to save AWS credits!

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = "cron(0 6 * * ? *)"
  schedule_expression_timezone = "Asia/Kolkata"

  target {
    arn      = aws_lambda_function.orchestrator_helper.arn
    role_arn = aws_iam_role.scheduler_role.arn
    input    = jsonencode({ action = "audit" })
  }
}

# ============================================================
# 6. OUTPUTS
# ============================================================

output "state_machine_arn" {
  value = aws_sfn_state_machine.apix_orchestrator.arn
}

output "sns_topic_arn" {
  value = aws_sns_topic.apix_alerts.arn
}
