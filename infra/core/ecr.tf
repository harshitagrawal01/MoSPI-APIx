# 1. ECR Repository (Docker images store karne ke liye)
resource "aws_ecr_repository" "scraper_repo" {
  name                 = "apix-scraper-worker"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = false
  }
}

# 2. Lifecycle Policy (Sirf latest 5 images rakho, purani delete -> Storage cost bachao)
resource "aws_ecr_lifecycle_policy" "scraper_repo_policy" {
  repository = aws_ecr_repository.scraper_repo.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep only the last 5 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 5
        }
        action = {
          type = "expire"
        }
      }
    ]
  })
}