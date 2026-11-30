output "vpc_id" {
  value = aws_vpc.main.id
}

output "public_subnet_ids" {
  value = [aws_subnet.public_1.id, aws_subnet.public_2.id]
}

output "scraper_sg_id" {
  value = aws_security_group.scraper_sg.id
}

output "data_lake_bucket_name" {
  value = aws_s3_bucket.data_lake.bucket
}

output "ecr_repository_url" {
  value = aws_ecr_repository.scraper_repo.repository_url
}

output "ecs_execution_role_arn" {
  value = aws_iam_role.ecs_execution_role.arn
}

output "ecs_task_role_arn" {
  value = aws_iam_role.ecs_task_role.arn
}