terraform {
  required_version = ">= 1.6"

  backend "s3" {
    bucket = "acme-tfstate"
    key    = "production/terraform.tfstate"
    region = "eu-central-1"
  }
}

provider "aws" {
  region = "eu-central-1"
}

variable "vpc_cidr" {
  type = string
}

variable "office_cidr" {
  type = string
}

module "network" {
  source      = "../../modules/network"
  environment = "production"
  vpc_cidr    = var.vpc_cidr
  office_cidr = var.office_cidr
}

module "iam" {
  source              = "../../modules/iam"
  environment         = "production"
  artifact_bucket_arn = "arn:aws:s3:::acme-artifacts-production"
}

resource "aws_db_instance" "shop" {
  identifier             = "shop-production"
  engine                 = "postgres"
  instance_class         = "db.m6g.large"
  allocated_storage      = 200
  storage_encrypted      = true
  deletion_protection    = true
  skip_final_snapshot    = false
  backup_retention_period = 14
  vpc_security_group_ids = [module.network.db_sg_id]
}
