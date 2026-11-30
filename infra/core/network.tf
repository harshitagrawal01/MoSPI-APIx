# 1. VPC (Tumhara apna private network)
resource "aws_vpc" "main" {
  cidr_block           = "10.0.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = "mospi-vpc"
  }
}

# 2. Internet Gateway (Free internet access ka darwaza)
resource "aws_internet_gateway" "igw" {
  vpc_id = aws_vpc.main.id

  tags = {
    Name = "mospi-igw"
  }
}

# 3. Two Public Subnets (High Availability ke liye 2 alag AZs)
resource "aws_subnet" "public_1" {
  vpc_id                  = aws_vpc.main.id
  cidr_block              = "10.0.1.0/24"
  availability_zone       = "ap-south-1a"
  map_public_ip_on_launch = true

  tags = {
    Name = "mospi-public-subnet-1a"
  }
}

resource "aws_subnet" "public_2" {
  vpc_id                  = aws_vpc.main.id
  cidr_block              = "10.0.2.0/24"
  availability_zone       = "ap-south-1b"
  map_public_ip_on_launch = true

  tags = {
    Name = "mospi-public-subnet-1b"
  }
}

# 4. Public Route Table (Internet traffic ko IGW par bhejne ka rasta)
resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.igw.id
  }

  tags = {
    Name = "mospi-public-rt"
  }
}

# Dono subnets ko Route Table se jodo
resource "aws_route_table_association" "public_1" {
  subnet_id      = aws_subnet.public_1.id
  route_table_id = aws_route_table.public.id
}

resource "aws_route_table_association" "public_2" {
  subnet_id      = aws_subnet.public_2.id
  route_table_id = aws_route_table.public.id
}

# 5. Free S3 Gateway VPC Endpoint (S3 uploads ke liye free private tunnel)
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.main.id
  service_name      = "com.amazonaws.ap-south-1.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.public.id]

  tags = {
    Name = "mospi-s3-endpoint"
  }
}

# 6. Zero-Inbound Security Group (Container Firewall)
# KYU: Koi ingress block nahi hai = Bahar se koi bhi connection block. Sirf egress (outbound) allowed.
resource "aws_security_group" "scraper_sg" {
  name        = "mospi-scraper-sg"
  description = "Zero inbound, all outbound for Fargate scraper tasks"
  vpc_id      = aws_vpc.main.id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name = "mospi-scraper-sg"
  }
}