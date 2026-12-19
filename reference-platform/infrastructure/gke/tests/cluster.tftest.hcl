# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Plan-only checks of the cluster configuration. The mock provider answers in place of
# Google Cloud, so the test needs no credential and contacts no cloud provider.

mock_provider "google" {
  # The provider validates IAM members and service account names, so the mock gives each
  # service account the form of a real one.
  mock_resource "google_service_account" {
    defaults = {
      email  = "heartwood-reference-nodes@synthetic-project.iam.gserviceaccount.com"
      member = "serviceAccount:heartwood-reference-nodes@synthetic-project.iam.gserviceaccount.com"
      name   = "projects/synthetic-project/serviceAccounts/heartwood-reference-nodes@synthetic-project.iam.gserviceaccount.com"
    }
  }
}

variables {
  project_id = "synthetic-project"
}

run "cluster" {
  command = plan

  assert {
    condition     = google_container_cluster.platform.datapath_provider == "ADVANCED_DATAPATH"
    error_message = "The cluster must use Dataplane V2, which enforces NetworkPolicy."
  }

  assert {
    condition     = google_container_cluster.platform.workload_identity_config[0].workload_pool == "synthetic-project.svc.id.goog"
    error_message = "The cluster must use the Workload Identity pool of its project."
  }

  assert {
    condition = alltrue([
      for pool in [google_container_node_pool.system, google_container_node_pool.gpu] :
      pool.node_config[0].workload_metadata_config[0].mode == "GKE_METADATA"
    ])
    error_message = "The system and GPU node pools must expose the GKE metadata server to pods."
  }

  assert {
    condition     = google_project_iam_member.nodes.role == "roles/container.defaultNodeServiceAccount"
    error_message = "The node service account must hold GKE's node role."
  }

  assert {
    condition = (
      google_project_iam_member.nodes.project == "synthetic-project"
      && google_project_iam_member.nodes.member == google_service_account.nodes.member
    )
    error_message = "The node role must be granted to the node service account in the cluster's project."
  }

  assert {
    condition = alltrue([
      for pool in [google_container_node_pool.system, google_container_node_pool.gpu] :
      pool.node_config[0].service_account == google_service_account.nodes.email
    ])
    error_message = "The system and GPU node pools must run as the dedicated node service account."
  }

  assert {
    condition     = google_container_node_pool.gpu.node_config[0].spot && google_container_node_pool.gpu.autoscaling[0].min_node_count == 0
    error_message = "The GPU pool must use spot nodes and scale from zero."
  }

  assert {
    condition = (
      google_container_node_pool.gpu.name == "gpu-l4-spot"
      && google_container_node_pool.gpu.node_locations == toset(["us-central1-a"])
    )
    error_message = "By default the GPU pool is the spot pool in the cluster's zone."
  }

  assert {
    condition = (
      google_container_node_pool.gpu.node_config[0].guest_accelerator[0].type == "nvidia-l4"
      && google_container_node_pool.gpu.node_config[0].guest_accelerator[0].count == 1
    )
    error_message = "Each GPU node must carry one NVIDIA L4 GPU."
  }

  assert {
    condition = [
      for taint in google_container_node_pool.gpu.node_config[0].taint :
      { key = taint.key, value = taint.value, effect = taint.effect }
      ] == [
      { key = "nvidia.com/gpu", value = "present", effect = "NO_SCHEDULE" }
    ]
    error_message = "The GPU pool must taint its nodes with exactly nvidia.com/gpu=present:NoSchedule."
  }

  assert {
    condition = alltrue([
      for pool in [google_container_node_pool.system, google_container_node_pool.gpu] :
      pool.node_config[0].kubelet_config[0].pod_pids_limit == 4096
    ])
    error_message = "The kubelet of every node pool must limit the processes of each pod."
  }

  assert {
    condition = alltrue([
      for pool in [google_container_node_pool.system, google_container_node_pool.gpu] :
      pool.node_config[0].image_type == "UBUNTU_CONTAINERD"
    ])
    error_message = "Every node pool must use the Ubuntu node image, whose kernel has Landlock."
  }

  assert {
    condition     = google_container_cluster.platform.addons_config[0].dns_cache_config[0].enabled == false
    error_message = "NodeLocal DNSCache must be off, because the network policies allow DNS to kube-dns pods."
  }

  assert {
    condition     = output.pod_address_range == "10.20.0.0/16"
    error_message = "The pod address range output must name the secondary range of the pods."
  }

  assert {
    condition = (
      google_compute_address.gateway.address_type == "EXTERNAL"
      && google_compute_address.gateway.region == "us-central1"
    )
    error_message = "The Gateway data plane must have a reserved external address in the cluster's region."
  }

  assert {
    condition     = length(google_container_node_pool.system.node_config[0].taint) == 0
    error_message = "The system pool must not taint its nodes."
  }

  assert {
    condition     = length(google_dns_record_set.platform) == 0 && length(google_service_account.dns01) == 0 && output.dns01_service_account == ""
    error_message = "Without a DNS zone the configuration must create no records and no service account for DNS-01 challenges."
  }

  assert {
    condition     = google_container_cluster.platform.min_master_version == "1.36"
    error_message = "The cluster must be created at the default Kubernetes minor version."
  }

  assert {
    condition = (
      length(google_gke_backup_backup_plan.platform) == 0
      && google_container_cluster.platform.addons_config[0].gke_backup_agent_config[0].enabled == false
    )
    error_message = "Without backup_enabled the configuration must create no backup plan and leave the agent off."
  }

  # The configuration is one module without child modules, so its files are the whole
  # configuration.
  assert {
    condition = alltrue([
      for file in setunion(fileset(path.module, "**/*.tf"), fileset(path.module, "**/*.tf.json")) :
      length(regexall("google_service_account_key", file("${path.module}/${file}"))) == 0
    ])
    error_message = "The configuration must not create or read service account keys."
  }

  # A restore plan that holds restores cannot be destroyed by the provider, so
  # gke_deployment.py creates and deletes restore plans.
  assert {
    condition = alltrue([
      for file in setunion(fileset(path.module, "**/*.tf"), fileset(path.module, "**/*.tf.json")) :
      length(regexall("google_gke_backup_restore_plan", file("${path.module}/${file}"))) == 0
    ])
    error_message = "The configuration must not declare a restore plan."
  }
}

run "backup" {
  command = plan

  variables {
    backup_enabled     = true
    kubernetes_version = "1.37"
  }

  assert {
    condition     = google_container_cluster.platform.addons_config[0].gke_backup_agent_config[0].enabled
    error_message = "With backup_enabled the cluster must run the Backup for GKE agent."
  }

  assert {
    condition     = google_container_cluster.platform.min_master_version == "1.37"
    error_message = "The cluster must be created at the given Kubernetes minor version."
  }

  assert {
    condition = (
      google_gke_backup_backup_plan.platform[0].name == "heartwood-reference"
      && google_gke_backup_backup_plan.platform[0].location == "us-central1"
      && google_gke_backup_backup_plan.platform[0].cluster == "projects/synthetic-project/locations/us-central1-a/clusters/heartwood-reference"
    )
    error_message = "The backup plan must carry the cluster's name, lie in its region and name the cluster by its path."
  }

  assert {
    condition = (
      google_gke_backup_backup_plan.platform[0].backup_config[0].selected_namespaces[0].namespaces == tolist(["heartwood-platform", "heartwood-sessions"])
      && google_gke_backup_backup_plan.platform[0].backup_config[0].include_secrets
      && google_gke_backup_backup_plan.platform[0].backup_config[0].include_volume_data
    )
    error_message = "The backup plan must cover exactly the two namespaces of the platform's state, with Secrets and volume data."
  }

  assert {
    condition = (
      google_gke_backup_backup_plan.platform[0].backup_config[0].permissive_mode != true
      && google_gke_backup_backup_plan.platform[0].backup_config[0].all_namespaces != true
      && length(google_gke_backup_backup_plan.platform[0].backup_config[0].encryption_key) == 0
    )
    error_message = "The backup plan must fail a backup that cannot be restored, and use Google-managed keys."
  }

  assert {
    condition = (
      google_gke_backup_backup_plan.platform[0].backup_schedule[0].cron_schedule == "17 9 * * *"
      && google_gke_backup_backup_plan.platform[0].backup_schedule[0].paused == false
      && google_gke_backup_backup_plan.platform[0].retention_policy[0].backup_retain_days == 30
      && google_gke_backup_backup_plan.platform[0].retention_policy[0].locked != true
      && google_gke_backup_backup_plan.platform[0].deactivated != true
    )
    error_message = "The backup plan must run daily, keep each backup for 30 days and stay changeable."
  }
}

run "backup_retention_range" {
  command = plan

  variables {
    backup_enabled     = true
    backup_retain_days = 0
  }

  expect_failures = [var.backup_retain_days]
}

run "backup_schedule_fields" {
  command = plan

  variables {
    backup_enabled       = true
    backup_cron_schedule = "daily"
  }

  expect_failures = [var.backup_cron_schedule]
}

run "kubernetes_patch_version" {
  command = plan

  variables {
    kubernetes_version = "1.36.4-gke.1469000"
  }

  expect_failures = [var.kubernetes_version]
}

run "pod_pids_limit_range" {
  command = plan

  variables {
    pod_pids_limit = 512
  }

  expect_failures = [var.pod_pids_limit]
}

run "gpu_on_demand_in_zones" {
  command = plan

  variables {
    gpu_provisioning = "on-demand"
    gpu_zones        = ["us-central1-b", "us-central1-c"]
  }

  assert {
    condition = (
      !google_container_node_pool.gpu.node_config[0].spot
      && google_container_node_pool.gpu.name == "gpu-l4-on-demand"
      && google_container_node_pool.gpu.location == "us-central1-a"
      && google_container_node_pool.gpu.node_locations == toset(["us-central1-b", "us-central1-c"])
    )
    error_message = "An on-demand GPU pool must add nodes in the given zones of the region."
  }

  assert {
    condition     = google_container_node_pool.gpu.autoscaling[0].min_node_count == 0 && google_container_node_pool.gpu.autoscaling[0].max_node_count == 1
    error_message = "The GPU pool must scale from zero to the bound in each zone."
  }
}

run "gpu_provisioning_unknown" {
  command = plan

  variables {
    gpu_provisioning = "preemptible"
  }

  expect_failures = [var.gpu_provisioning]
}

run "gpu_zone_of_another_region" {
  command = plan

  variables {
    gpu_zones = ["us-east1-b"]
  }

  expect_failures = [var.gpu_zones]
}

run "gpu_zone_repeated" {
  command = plan

  variables {
    gpu_zones = ["us-central1-b", "us-central1-b"]
  }

  expect_failures = [var.gpu_zones]
}

run "dns_zone" {
  command = plan

  variables {
    dns_zone = "heartwood"
    dns_name = "dev.heartwood.example.org"
  }

  assert {
    condition = (
      toset([for record in google_dns_record_set.platform : record.name]) == toset([
        "dev.heartwood.example.org.",
        "id.dev.heartwood.example.org.",
        "*.sessions.dev.heartwood.example.org.",
      ])
      && alltrue([for record in google_dns_record_set.platform : record.type == "A" && record.managed_zone == "heartwood"])
    )
    error_message = "The zone must hold A records for the console, sign-in and the session hosts."
  }

  assert {
    condition = (
      google_dns_managed_zone_iam_member.dns01[0].managed_zone == "heartwood"
      && google_dns_managed_zone_iam_member.dns01[0].role == "roles/dns.admin"
      && google_dns_managed_zone_iam_member.dns01[0].member == google_service_account.dns01[0].member
    )
    error_message = "The DNS-01 service account must administer the platform's zone only."
  }

  assert {
    condition = (
      google_service_account_iam_member.dns01[0].role == "roles/iam.workloadIdentityUser"
      && google_service_account_iam_member.dns01[0].member == "serviceAccount:synthetic-project.svc.id.goog[cert-manager/cert-manager]"
    )
    error_message = "Only the Kubernetes service account of cert-manager may act as the DNS-01 service account."
  }
}

run "dns_zone_without_name" {
  command = plan

  variables {
    dns_zone = "heartwood"
  }

  expect_failures = [var.dns_zone]
}

run "dns_name_with_trailing_dot" {
  command = plan

  variables {
    dns_name = "dev.heartwood.example.org."
  }

  expect_failures = [var.dns_name]
}

run "control_plane_access" {
  command = plan

  assert {
    condition = (
      google_container_cluster.platform.master_authorized_networks_config[0].gcp_public_cidrs_access_enabled == false
      && length(google_container_cluster.platform.master_authorized_networks_config[0].cidr_blocks) == 0
    )
    error_message = "Without an allowlist, the address of the Kubernetes API must accept no range, also none of Google Cloud."
  }

  assert {
    condition     = google_container_cluster.platform.control_plane_endpoints_config[0].dns_endpoint_config[0].allow_external_traffic
    error_message = "The DNS-based endpoint must accept requests that IAM authorizes."
  }
}

run "control_plane_allowlist" {
  command = plan

  variables {
    control_plane_allowlist = ["203.0.113.0/24", "198.51.100.7/32"]
  }

  assert {
    condition = (
      toset([for block in google_container_cluster.platform.master_authorized_networks_config[0].cidr_blocks : block.cidr_block])
      == toset(["203.0.113.0/24", "198.51.100.7/32"])
    )
    error_message = "The address of the Kubernetes API must accept exactly the ranges of the allowlist."
  }
}

run "control_plane_allowlist_without_prefix" {
  command = plan

  variables {
    control_plane_allowlist = ["203.0.113.7"]
  }

  expect_failures = [var.control_plane_allowlist]
}

run "control_plane_allowlist_ipv6" {
  command = plan

  variables {
    control_plane_allowlist = ["2001:db8::/32"]
  }

  expect_failures = [var.control_plane_allowlist]
}
