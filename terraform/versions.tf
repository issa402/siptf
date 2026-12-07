terraform {
  required_version = ">= 1.6, < 2.0"

  required_providers {
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

# Every apply must use credentials for the explicitly selected account.
provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
}

# AWS publishes AmazonIpSpaceChanged from us-east-1, so the subscription is
# created through a provider in that Region while all runtime resources use
# the default deployment Region above.
provider "aws" {
  alias               = "ip_notifications"
  region              = "us-east-1"
  allowed_account_ids = [var.account_id]
}
