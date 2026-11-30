terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }

  # Terraform apni state file is S3 bucket mein rakhega
  backend "s3" {
    bucket  = "mospi-tf-state-123456789012"
    key     = "core/terraform.tfstate"
    region  = "ap-south-1"
    encrypt = true
  }
}

provider "aws" {
  region = "ap-south-1"

  # Har resource par automatically yeh tags lag jayenge (Cost tracking ke liye best practice)
  default_tags {
    tags = {
      Project   = "MoSPI-Airfare-Index"
      ManagedBy = "Terraform"
      Owner     = "DevOps-A"
    }
  }
}

# Current AWS Account ID dynamically nikalne ke liye (baaki saari .tf files isko use karengi)
data "aws_caller_identity" "current" {}