# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

terraform {
  required_version = ">= 1.13.0"

  # The state bucket is given at init with -backend-config=bucket=PROJECT-heartwood-state;
  # reference-platform/tools/gke_project.py setup creates it.
  backend "gcs" {}

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.11"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
