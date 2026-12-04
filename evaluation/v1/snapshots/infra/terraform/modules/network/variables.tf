variable "environment" {
  type = string
}

variable "vpc_cidr" {
  type = string
}

variable "office_cidr" {
  type        = string
  description = "The office range. It may reach the admin port."
}

variable "admin_port" {
  type    = number
  default = 8443
}
