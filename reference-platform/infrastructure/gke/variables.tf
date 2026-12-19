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
  description = "Upper bound of the GPU node pool autoscaler in each of the pool's zones. The pool scales from zero."
  type        = number
  default     = 1
}

variable "gpu_provisioning" {
  description = "Provisioning model of the GPU nodes: spot, which Compute Engine can preempt and offers at a lower price, or on-demand."
  type        = string
  default     = "spot"

  validation {
    condition     = contains(["spot", "on-demand"], var.gpu_provisioning)
    error_message = "gpu_provisioning must be spot or on-demand."
  }
}

variable "gpu_zones" {
  description = "Zones of the region in which the GPU node pool may add nodes. Empty places the pool in the cluster's zone."
  type        = list(string)
  default     = []

  validation {
    condition = (
      length(distinct(var.gpu_zones)) == length(var.gpu_zones)
      && alltrue([for zone in var.gpu_zones : can(regex("^${var.region}-[a-z]$", zone))])
    )
    error_message = "gpu_zones must name distinct zones of the region, such as us-central1-b."
  }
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

variable "control_plane_allowlist" {
  description = "IPv4 address ranges that may connect to the address of the Kubernetes API, such as 203.0.113.0/24. The cluster's nodes are always allowed. Empty allows no other address; the DNS-based endpoint stays reachable with IAM."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for range in var.control_plane_allowlist : can(cidrhost(range, 0)) && can(regex("^[0-9.]+/[0-9]+$", range))])
    error_message = "control_plane_allowlist must hold IPv4 address ranges in CIDR notation."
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

variable "kubernetes_version" {
  description = "Kubernetes minor version at which the cluster is created, such as 1.36. GKE chooses the patch version. A restore creates the cluster at the minor version of the backup's cluster, or at the lowest one above it that the release channel offers and that can take the backup. The version of an existing cluster follows its release channel."
  type        = string
  default     = "1.36"

  validation {
    condition     = can(regex("^1[.][0-9]{1,3}$", var.kubernetes_version))
    error_message = "kubernetes_version must be a minor version such as 1.36."
  }
}

variable "backup_enabled" {
  description = "Enables the Backup for GKE agent in the cluster and creates the backup plan of the platform's namespaces."
  type        = bool
  default     = false
}

variable "backup_cron_schedule" {
  description = "Cron schedule of the backup plan in UTC, with at least 10 minutes between two backups."
  type        = string
  default     = "17 9 * * *"

  validation {
    condition     = can(regex("^[0-9*/,-]+( [0-9A-Za-z*/,-]+){4}$", var.backup_cron_schedule))
    error_message = "backup_cron_schedule must be a cron expression of five fields."
  }
}

variable "backup_retain_days" {
  description = "Days after which Backup for GKE deletes a backup."
  type        = number
  default     = 30

  validation {
    condition     = var.backup_retain_days >= 1 && var.backup_retain_days <= 365 && floor(var.backup_retain_days) == var.backup_retain_days
    error_message = "backup_retain_days must be a whole number from 1 to 365."
  }
}

variable "kept_backup_plan" {
  description = "Name of a backup plan of this cluster that an earlier removal kept outside the state, which the plan imports; gke_deployment.py sets it."
  type        = string
  default     = ""
}
