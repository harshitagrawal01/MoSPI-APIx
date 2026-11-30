terraform {
  required_version = ">= 1.5.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }

  backend "s3" {
    bucket  = "mospi-tf-state-123456789012"
    key     = "compute/terraform.tfstate"
    region  = "ap-south-1"
    encrypt = true
  }
}

provider "aws" {
  region = "ap-south-1"

  default_tags {
    tags = {
      Project   = "MoSPI-Airfare-Index"
      ManagedBy = "Terraform"
      Owner     = "DevOps-B"
    }
  }
}

data "aws_caller_identity" "current" {}

# Dev-A ke 'infra/core' outputs ko padhne ke liye
data "terraform_remote_state" "core" {
  backend = "s3"
  config = {
    bucket = "mospi-tf-state-123456789012"
    key    = "core/terraform.tfstate"
    region = "ap-south-1"
  }
}
