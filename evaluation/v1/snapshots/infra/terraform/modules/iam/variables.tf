variable "environment" {
  type = string
}

variable "artifact_bucket_arn" {
  type        = string
  description = "The bucket releases are published to."
}
