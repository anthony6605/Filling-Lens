# FilingLens on one EC2 server (D-053): the same Docker Compose stack as on a laptop, with S3
# instead of RustFS, secrets from SSM Parameter Store, no inbound ports (Session Manager only)
# and a budget alarm. See the README, "Phase 6".

data "aws_caller_identity" "current" {}

# Latest Ubuntu 24.04 LTS arm64 image, published by Canonical in SSM Parameter Store.
data "aws_ssm_parameter" "ubuntu" {
  name = "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"
}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

locals {
  account_id = data.aws_caller_identity.current.account_id
  # Secrets the owner puts here with `make cloud-secrets` (never in Terraform state).
  parameter_arn = "arn:aws:ssm:${var.region}:${local.account_id}:parameter/filinglens"
}

# ------------------------------------------------------------------ bucket: filings, releases, backups
resource "aws_s3_bucket" "data" {
  #checkov:skip=CKV_AWS_144:One region is enough: every object can be downloaded again from the SEC, and the database has nightly backups
  #checkov:skip=CKV_AWS_145:SSE-S3 (AES256) encryption; a KMS key would add cost and nothing for one owner
  #checkov:skip=CKV_AWS_18:Access logs would be a second bucket to pay for; only the server's role and the owner use this one
  #checkov:skip=CKV2_AWS_62:Nothing reacts to bucket events
  bucket        = "filinglens-${local.account_id}-${var.region}"
  force_destroy = var.force_destroy_bucket
}

# A deleted or overwritten object (a backup, a release) can be recovered for 7 days.
resource "aws_s3_bucket_versioning" "data" {
  bucket = aws_s3_bucket.data.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "data" {
  bucket                  = aws_s3_bucket.data.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "data" {
  bucket = aws_s3_bucket.data.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "data" {
  bucket     = aws_s3_bucket.data.id
  depends_on = [aws_s3_bucket_versioning.data]

  rule {
    id     = "expire-backups"
    status = "Enabled"
    filter {
      prefix = "backups/"
    }
    expiration {
      days = var.backup_retention_days
    }
  }

  rule {
    id     = "expire-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
    expiration {
      expired_object_delete_marker = true
    }
  }

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

# ------------------------------------------------------------------ permissions for the server
resource "aws_iam_role" "server" {
  name = "filinglens-server"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Shell, port forwarding and Run Command with AWS Session Manager: no SSH, no open ports.
resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.server.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy" "server" {
  name = "filinglens-server"
  role = aws_iam_role.server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ListBucket"
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:GetBucketLocation"]
        Resource = aws_s3_bucket.data.arn
      },
      {
        Sid      = "ReadWriteObjects"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = "${aws_s3_bucket.data.arn}/*"
      },
      {
        Sid      = "ReadFilinglensSecrets"
        Effect   = "Allow"
        Action   = ["ssm:GetParametersByPath", "ssm:GetParameter", "ssm:GetParameters"]
        Resource = [local.parameter_arn, "${local.parameter_arn}/*"]
      }
    ]
  })
}

resource "aws_iam_instance_profile" "server" {
  name = "filinglens-server"
  role = aws_iam_role.server.name
}

# ------------------------------------------------------------------ network: nothing gets in
resource "aws_security_group" "server" {
  name        = "filinglens-server"
  description = "FilingLens server: no inbound access, outbound web and mail only"
  vpc_id      = data.aws_vpc.default.id
  # DNS (the VPC resolver) and time sync are not filtered by security groups.

  egress {
    description = "HTTPS: SEC EDGAR, the Claude API, S3, SSM, Docker and Hugging Face downloads"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "HTTP: Ubuntu package mirrors"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "SMTP submission for filing alerts (only used when SMTP_HOST is set)"
    from_port   = 587
    to_port     = 587
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# ------------------------------------------------------------------ the server
resource "aws_instance" "server" {
  #checkov:skip=CKV_AWS_88:A public IP gives outbound internet without a NAT gateway (about $33/month); no port is open inbound
  #checkov:skip=CKV_AWS_126:Detailed (1-minute) monitoring costs extra; 5-minute metrics are enough here
  ami                         = data.aws_ssm_parameter.ubuntu.value
  instance_type               = var.instance_type
  subnet_id                   = data.aws_subnets.default.ids[0]
  vpc_security_group_ids      = [aws_security_group.server.id]
  iam_instance_profile        = aws_iam_instance_profile.server.name
  associate_public_ip_address = true # outbound internet without a NAT gateway
  ebs_optimized               = true

  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    region         = var.region
    bucket         = aws_s3_bucket.data.bucket
    filinglens_env = var.filinglens_env
  })

  # "standard" CPU credits: when the burst budget runs out the server slows down instead of
  # billing extra ("unlimited" is the default for t4g).
  credit_specification {
    cpu_credits = "standard"
  }

  metadata_options {
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 2          # containers are one network hop further away
  }

  root_block_device {
    volume_size = var.root_volume_gb
    volume_type = "gp3"
    encrypted   = true
  }

  # The database lives on this disk: a newer Ubuntu image or an edited boot script must not
  # replace the server. Code changes go out with `make cloud-deploy` instead.
  lifecycle {
    ignore_changes = [ami, user_data]
  }

  tags = {
    Name = "filinglens-server"
  }
}

# ------------------------------------------------------------------ cost alarm
resource "aws_budgets_budget" "monthly" {
  name         = "filinglens-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.alert_email]
  }
}
