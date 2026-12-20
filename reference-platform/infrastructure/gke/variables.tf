# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

variable "project_id" {
  description = "Google Cloud project that holds the cluster."
  type        = string
}

variable "region" {
  description = "Region of the network and subnet."
  type        = string
  default     = "us-central1"
}

variable "zone" {
  description = "Zone of the cluster and its node pools. It must offer NVIDIA L4 GPUs."
  type        = string
  default     = "us-central1-a"
}

variable "cluster_name" {
  description = "Name of the cluster; also the prefix of the network, subnet and node service account."
  type        = string
  default     = "heartwood-reference"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,19}$", var.cluster_name))
    error_message = "cluster_name must start with a letter and have at most 20 lowercase letters, digits or hyphens."
  }
}

variable "system_machine_type" {
  description = "Machine type of the system node pool."
  type        = string
  default     = "t2d-standard-8"
}

variable "system_node_count_max" {
  description = "Upper bound of the system node pool autoscaler."
  type        = number
  default     = 3
}

variable "gpu_machine_type" {
  description = "Machine type of the GPU node pool; G2 machine types carry NVIDIA L4 GPUs."
  type        = string
  default     = "g2-standard-8"
}

variable "gpu_node_count_max" {
  description = "Upper bound of the GPU node pool autoscaler. The pool scales from zero."
  type        = number
  default     = 1
}

variable "pod_pids_limit" {
  description = "Maximum number of processes in one pod, which the kubelet enforces on every node."
  type        = number
  default     = 4096

  validation {
    condition     = var.pod_pids_limit >= 1024 && var.pod_pids_limit <= 4194304 && floor(var.pod_pids_limit) == var.pod_pids_limit
    error_message = "pod_pids_limit must be a whole number from 1024 to 4194304, the range GKE accepts."
  }
}

variable "dns_zone" {
  description = "Name of the Cloud DNS zone in the project that holds the platform's records and answers its certificate's DNS-01 challenges. Empty creates no records, service account or certificate."
  type        = string
  default     = ""

  validation {
    condition     = var.dns_zone == "" || var.dns_name != ""
    error_message = "dns_zone needs dns_name."
  }
}

variable "dns_name" {
  description = "DNS name of the platform in dns_zone, without a trailing dot, such as dev.heartwood.example.org. The console answers at this name, sign-in at id. below it and each session at a host below sessions."
  type        = string
  default     = ""

  validation {
    condition     = var.dns_name == "" || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.dns_name))
    error_message = "dns_name must be a lowercase DNS name with at least two labels and without a trailing dot."
  }
}
