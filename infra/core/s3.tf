# 1. Main Data Lake Bucket (CSVs, AI patches, aur logs ke liye)
resource "aws_s3_bucket" "data_lake" {
  bucket = "mospi-apix-data-${data.aws_caller_identity.current.account_id}"
}

# 2. Versioning (Overwrite hone par purana version safe rahe)
resource "aws_s3_bucket_versioning" "data_lake_ver" {
  bucket = aws_s3_bucket.data_lake.id
  versioning_configuration {
    status = "Enabled"
  }
}

# 3. Server-Side Encryption (Free AES256 encryption)
resource "aws_s3_bucket_server_side_encryption_configuration" "data_lake_enc" {
  bucket = aws_s3_bucket.data_lake.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# 4. Block Public Access (Data leak se bachav)
resource "aws_s3_bucket_public_access_block" "data_lake_block" {
  bucket                  = aws_s3_bucket.data_lake.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# 5. Lifecycle Rule (Sirf 'logs/' folder ke 90 din purane files auto-delete)
resource "aws_s3_bucket_lifecycle_configuration" "data_lake_lifecycle" {
  bucket = aws_s3_bucket.data_lake.id

  rule {
    id     = "expire-old-logs"
    status = "Enabled"

    filter {
      prefix = "logs/"
    }

    expiration {
      days = 90
    }
  }
}