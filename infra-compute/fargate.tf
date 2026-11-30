# ==========================================
# 1. FETCH SECRETS FROM AWS SECRETS MANAGER
# ==========================================
# KYU: Asli keys code ya tfstate mein nahi aayengi, sirf unka ARN reference aayega!

data "aws_secretsmanager_secret" "tailscale_key" {
  name = "mospi/tailscale-key"
}

data "aws_secretsmanager_secret" "nvidia_api_key" {
  name = "mospi/nvidia-api-key"
}

# ==========================================
# 2. ECS CLUSTER & CLOUDWATCH LOGS
# ==========================================

resource "aws_ecs_cluster" "scraper_cluster" {
  name = "apix-scraper-cluster"
}

resource "aws_cloudwatch_log_group" "ecs_log_group" {
  name              = "/ecs/apix-worker"
  retention_in_days = 7
}

# ==========================================
# 3. FARGATE TASK DEFINITION (WITH SECRETS & STOP TIMEOUT)
# ==========================================

resource "aws_ecs_task_definition" "scraper_worker" {
  family                   = "apix-scraper-worker-task"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = "2048"
  memory                   = "8192"

  execution_role_arn = data.terraform_remote_state.core.outputs.ecs_execution_role_arn
  task_role_arn      = data.terraform_remote_state.core.outputs.ecs_task_role_arn

  container_definitions = jsonencode([
    {
      # --- CONTAINER 1: Tailscale 5G Sidecar ---
      name      = "tailscale-sidecar"
      image     = "tailscale/tailscale:latest"
      cpu       = 256
      memory    = 512
      essential = true

      environment = [
        { name = "TS_USERSPACE", value = "true" },
        { name = "TS_SOCKS5_SERVER", value = "127.0.0.1:1055" },
        { name = "TS_EXTRA_ARGS", value = "--exit-node=100.64.0.10" }
      ]

      # Fargate boot time par Secrets Manager se TS_AUTHKEY inject karega
      secrets = [
        {
          name      = "TS_AUTHKEY"
          valueFrom = data.aws_secretsmanager_secret.tailscale_key.arn
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.ecs_log_group.name
          "awslogs-region"        = "ap-south-1"
          "awslogs-stream-prefix" = "tailscale"
        }
      }
    },
    {
      # --- CONTAINER 2: Playwright Scraper ---
      name        = "scraper-container"
      image       = "${data.terraform_remote_state.core.outputs.ecr_repository_url}:latest"
      cpu         = 1792
      memory      = 7680
      essential   = true
      stopTimeout = 120  # SIGTERM milne par S3 par partial CSV flush karne ke liye 120s grace period

      dependsOn = [
        {
          containerName = "tailscale-sidecar"
          condition     = "START"
        }
      ]

      environment = [
        {
          name  = "S3_BUCKET_NAME"
          value = data.terraform_remote_state.core.outputs.data_lake_bucket_name
        },
        {
          name  = "PROXY_SERVER"
          value = "socks5://127.0.0.1:1055"
        },
        {
          name  = "OTA"
          value = "easemytrip"
        }
      ]

      # Fargate boot time par Secrets Manager se NVIDIA_API_KEY inject karega
      secrets = [
        {
          name      = "NVIDIA_API_KEY"
          valueFrom = data.aws_secretsmanager_secret.nvidia_api_key.arn
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.ecs_log_group.name
          "awslogs-region"        = "ap-south-1"
          "awslogs-stream-prefix" = "scraper"
        }
      }
    }
  ])
}

# ==========================================
# 4. OUTPUTS
# ==========================================

output "ecs_cluster_name" {
  value = aws_ecs_cluster.scraper_cluster.name
}

output "task_definition_family" {
  value = aws_ecs_task_definition.scraper_worker.family
}

output "public_subnet_ids" {
  value = data.terraform_remote_state.core.outputs.public_subnet_ids
}

output "scraper_sg_id" {
  value = data.terraform_remote_state.core.outputs.scraper_sg_id
}
