# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

output "cluster_name" {
  description = "Name of the cluster."
  value       = google_container_cluster.platform.name
}

output "cluster_location" {
  description = "Zone of the cluster."
  value       = google_container_cluster.platform.location
}

output "workload_pool" {
  description = "Workload Identity pool of the cluster."
  value       = google_container_cluster.platform.workload_identity_config[0].workload_pool
}

output "system_node_pool" {
  description = "Name of the node pool that runs the platform's own pods."
  value       = google_container_node_pool.system.name
}

output "gpu_node_pool" {
  description = "Name of the NVIDIA L4 node pool."
  value       = google_container_node_pool.gpu.name
}

output "pod_address_range" {
  description = "Address range of the cluster's pods, from which the Gateway data plane connects."
  value       = one([for range in google_compute_subnetwork.platform.secondary_ip_range : range.ip_cidr_range if range.range_name == "pods"])
}

output "gateway_address" {
  description = "Reserved external address of the Gateway data plane's load balancer."
  value       = google_compute_address.gateway.address
}

output "pod_pids_limit" {
  description = "Maximum number of processes in one pod that the kubelet of every node enforces."
  value       = var.pod_pids_limit
}

output "dns01_service_account" {
  description = "Email of the service account that answers DNS-01 challenges in dns_zone, or an empty string without a zone."
  value       = try(google_service_account.dns01[0].email, "")
}
