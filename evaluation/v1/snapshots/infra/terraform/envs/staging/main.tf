terraform {
  required_version = ">= 1.6"

  backend "s3" {
    bucket = "acme-tfstate"
    key    = "staging/terraform.tfstate"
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
  environment = "staging"
  vpc_cidr    = var.vpc_cidr
  office_cidr = var.office_cidr
}

module "iam" {
  source              = "../../modules/iam"
  environment         = "staging"
  artifact_bucket_arn = "arn:aws:s3:::acme-artifacts-staging"
}
