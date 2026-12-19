# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Zonal GKE Standard cluster for the reference platform: Dataplane V2 enforces
# NetworkPolicy, Workload Identity replaces node credentials for workloads, and an
# NVIDIA L4 node pool of spot or on-demand nodes scales from zero for GPU jobs.

resource "google_project_service" "required" {
  for_each = toset(["compute.googleapis.com", "container.googleapis.com"])

  service = each.value
  # Removing this configuration leaves the APIs enabled for other users of the project.
  disable_on_destroy = false
}

resource "google_compute_network" "platform" {
  name                    = var.cluster_name
  auto_create_subnetworks = false

  depends_on = [google_project_service.required]
}

resource "google_compute_subnetwork" "platform" {
  name                     = var.cluster_name
  region                   = var.region
  network                  = google_compute_network.platform.id
  ip_cidr_range            = "10.10.0.0/20"
  private_ip_google_access = true

  secondary_ip_range {
    range_name    = "pods"
    ip_cidr_range = "10.20.0.0/16"
  }

  secondary_ip_range {
    range_name    = "services"
    ip_cidr_range = "10.30.0.0/20"
  }
}

# Nodes run as a dedicated service account with GKE's node role, which covers logs and
# metrics. No service account key is created.
resource "google_service_account" "nodes" {
  account_id   = "${var.cluster_name}-nodes"
  display_name = "Nodes of ${var.cluster_name}"

  depends_on = [google_project_service.required]
}

resource "google_project_iam_member" "nodes" {
  project = var.project_id
  role    = "roles/container.defaultNodeServiceAccount"
  member  = google_service_account.nodes.member
}

resource "google_container_cluster" "platform" {
  name     = var.cluster_name
  location = var.zone

  network         = google_compute_network.platform.id
  subnetwork      = google_compute_subnetwork.platform.id
  networking_mode = "VPC_NATIVE"

  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }

  # Dataplane V2 enforces Kubernetes NetworkPolicy.
  datapath_provider = "ADVANCED_DATAPATH"

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # The platform's network policies allow DNS to the pods labelled k8s-app=kube-dns.
  # With NodeLocal DNSCache, queries go to the cache's pods, which carry another label,
  # so a pod under an egress policy cannot resolve names.
  addons_config {
    dns_cache_config {
      enabled = false
    }

    # The agent of Backup for GKE, which takes the backups of the plan below and carries
    # out restores.
    gke_backup_agent_config {
      enabled = var.backup_enabled
    }
  }

  release_channel {
    channel = "REGULAR"
  }

  # Without initial_node_count and node_config the cluster has no default node pool,
  # which GKE supports from 1.36.4-gke.1469000; every node belongs to the node pools
  # below. GKE resolves the minor version to a patch that the release channel offers.
  min_master_version = var.kubernetes_version

  # Nodes have public addresses to pull images from GHCR without Cloud NAT. The control
  # plane's address accepts connections only from the cluster's nodes and from the ranges
  # of control_plane_allowlist, without the addresses of other Google Cloud customers.
  master_authorized_networks_config {
    gcp_public_cidrs_access_enabled = false

    dynamic "cidr_blocks" {
      for_each = var.control_plane_allowlist

      content {
        cidr_block = cidr_blocks.value
      }
    }
  }

  # The DNS-based endpoint accepts a request from any address only with a Google Cloud
  # credential that holds container.clusters.connect on the cluster, before Kubernetes
  # authorizes it. The deployment tools and the deployment function use it.
  control_plane_endpoints_config {
    dns_endpoint_config {
      allow_external_traffic = true
    }
  }

  # The documented removal procedure deletes the cluster with `tofu destroy`.
  deletion_protection = false

  lifecycle {
    # The version applies when the cluster is created. Afterwards the release channel
    # upgrades the cluster, and a cluster that a restore created at a later minor
    # version keeps it.
    ignore_changes = [min_master_version]
  }
}

resource "google_container_node_pool" "system" {
  name     = "system"
  cluster  = google_container_cluster.platform.id
  location = var.zone

  # Nodes start only after their service account holds the node role.
  depends_on = [google_project_iam_member.nodes]

  autoscaling {
    min_node_count = 1
    max_node_count = var.system_node_count_max
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type = var.system_machine_type
    # The sandbox needs Landlock, which the kernel of Container-Optimized OS does not have.
    image_type      = "UBUNTU_CONTAINERD"
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # The kubelet limits the processes of each pod; GKE sets no limit by default.
    kubelet_config {
      pod_pids_limit = var.pod_pids_limit
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }
  }
}

resource "google_container_node_pool" "gpu" {
  name     = "gpu-l4-${var.gpu_provisioning}"
  cluster  = google_container_cluster.platform.id
  location = var.zone
  # The pool may add nodes in other zones of the region. A GPU task's workspace claim is
  # provisioned in the zone of the node that its worker is scheduled to, and the task's
  # executor runs on that node.
  node_locations = length(var.gpu_zones) > 0 ? var.gpu_zones : [var.zone]

  # Nodes start only after their service account holds the node role.
  depends_on = [google_project_iam_member.nodes]

  # The pool has no nodes until a pod requests a GPU.
  initial_node_count = 0

  autoscaling {
    min_node_count = 0
    max_node_count = var.gpu_node_count_max
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type = var.gpu_machine_type
    # The sandbox needs Landlock, which the kernel of Container-Optimized OS does not have.
    image_type      = "UBUNTU_CONTAINERD"
    spot            = var.gpu_provisioning == "spot"
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    # GKE installs the driver. GKE adds this taint itself only when another node pool
    # exists first, so the pool sets it explicitly.
    taint {
      key    = "nvidia.com/gpu"
      value  = "present"
      effect = "NO_SCHEDULE"
    }

    guest_accelerator {
      type  = "nvidia-l4"
      count = 1

      gpu_driver_installation_config {
        gpu_driver_version = "DEFAULT"
      }
    }

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    # The kubelet limits the processes of each pod; GKE sets no limit by default.
    kubelet_config {
      pod_pids_limit = var.pod_pids_limit
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }
  }
}

# The external address of the Gateway data plane's load balancer, reserved so that it
# stays the same when the load balancer is created again.
resource "google_compute_address" "gateway" {
  name         = "${var.cluster_name}-gateway"
  region       = var.region
  address_type = "EXTERNAL"

  depends_on = [google_project_service.required]
}

# With a Cloud DNS zone, the console answers at the platform's name, sign-in at id.
# below it, and each session at a host below sessions., all at the Gateway address.
resource "google_dns_record_set" "platform" {
  for_each = var.dns_zone == "" ? toset([]) : toset(["", "id.", "*.sessions."])

  managed_zone = var.dns_zone
  name         = "${each.key}${var.dns_name}."
  type         = "A"
  ttl          = 300
  rrdatas      = [google_compute_address.gateway.address]
}

# cert-manager answers the DNS-01 challenges of the platform's certificate in the zone as
# this service account, through Workload Identity, with DNS administration of that zone
# only. No narrower predefined role covers the record changes, so the account can also
# change the zone's IAM policy. No service account key is created.
resource "google_service_account" "dns01" {
  count = var.dns_zone == "" ? 0 : 1

  account_id   = "${var.cluster_name}-dns01"
  display_name = "DNS-01 challenges of ${var.cluster_name}"

  depends_on = [google_project_service.required]
}

resource "google_dns_managed_zone_iam_member" "dns01" {
  count = var.dns_zone == "" ? 0 : 1

  managed_zone = var.dns_zone
  role         = "roles/dns.admin"
  member       = google_service_account.dns01[0].member
}

# The Kubernetes service account cert-manager/cert-manager acts as the service account.
# The cluster's Workload Identity pool exists once the cluster does.
resource "google_service_account_iam_member" "dns01" {
  count = var.dns_zone == "" ? 0 : 1

  service_account_id = google_service_account.dns01[0].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${google_container_cluster.platform.workload_identity_config[0].workload_pool}[cert-manager/cert-manager]"
}

# With backup_enabled, Backup for GKE takes scheduled backups of the two namespaces that
# hold the platform's state: the Kubernetes objects with the Secrets, and a Persistent
# Disk snapshot of each volume. The backups lie outside the cluster, in the cluster's
# region. Session namespaces and job namespaces are outside the plan, because the
# platform creates them again. Restores are created by gke_deployment.py, which also
# takes the backups for which the platform is stopped.
resource "google_gke_backup_backup_plan" "platform" {
  count = var.backup_enabled ? 1 : 0

  name     = var.cluster_name
  location = var.region
  # The path of the cluster, written out so that it is known before the cluster exists
  # and a plan that outlived an earlier cluster of this name is kept.
  cluster = "projects/${var.project_id}/locations/${var.zone}/clusters/${var.cluster_name}"

  backup_config {
    include_volume_data = true
    include_secrets     = true

    selected_namespaces {
      namespaces = ["heartwood-platform", "heartwood-sessions"]
    }
  }

  backup_schedule {
    cron_schedule = var.backup_cron_schedule
    paused        = false
  }

  retention_policy {
    backup_retain_days = var.backup_retain_days
  }

  depends_on = [google_container_cluster.platform]

  lifecycle {
    # gke_deployment.py pauses the schedule for a suspension, a restore and a removal
    # that keeps the backups, and continues it once the platform runs.
    ignore_changes = [backup_schedule[0].paused]
  }
}

# A plan that an earlier removal kept outside the state is imported by the plan that
# creates the new cluster, so the state changes only when that plan is applied.
import {
  for_each = var.kept_backup_plan == "" ? toset([]) : toset([var.kept_backup_plan])
  to       = google_gke_backup_backup_plan.platform[0]
  id       = each.value
}
