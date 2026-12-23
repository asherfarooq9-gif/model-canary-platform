variable "name" {
  description = "Prefix for every resource."
  type        = string
  default     = "model-canary"
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "eu-central-1"
}

variable "vpc_cidr" {
  description = "Address range of the VPC. Subnets are cut from it as /20 blocks."
  type        = string
  default     = "10.0.0.0/16"
  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0)) && endswith(var.vpc_cidr, "/16")
    error_message = "Use a valid /16 range."
  }
}

variable "availability_zones" {
  description = "Zones for the nodes. EKS needs at least two."
  type        = list(string)
  default     = ["eu-central-1a", "eu-central-1b"]
  validation {
    condition     = length(var.availability_zones) >= 2
    error_message = "EKS needs at least two availability zones."
  }
}

variable "api_allowed_cidrs" {
  description = "Addresses that may reach the Kubernetes API from the internet. Empty means private access only."
  type        = list(string)
  default     = []
  validation {
    condition     = !contains(var.api_allowed_cidrs, "0.0.0.0/0")
    error_message = "Opening the Kubernetes API to the whole internet is not allowed."
  }
}

variable "kubernetes_version" {
  description = "EKS version."
  type        = string
  default     = "1.35"
}

variable "node_instance_type" {
  description = "Machine type of the worker nodes."
  type        = string
  default     = "m7i.large"
}

variable "github_repository" {
  description = "owner/name of the only repository whose main branch may push images."
  type        = string
  default     = "asherfarooq9-gif/model-canary-platform"
}

variable "cluster_admin_arn" {
  description = "IAM role that administers the cluster. Nobody else gets in, not even the creator."
  type        = string
  validation {
    condition     = can(regex("^arn:[^:]+:iam::[0-9]{12}:role/", var.cluster_admin_arn))
    error_message = "Give the ARN of an IAM role."
  }
}
