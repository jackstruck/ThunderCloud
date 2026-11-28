variable "enable_telegram_runtime" {
  description = "Create the Telegram importer VM and schedule after credentials and migration are ready."
  type        = bool
  default     = false
}

variable "telegram_import_image" {
  description = "Immutable Artifact Registry digest for the Telegram importer and controller."
  type        = string
  default     = null
}

variable "telegram_run_enabled" {
  description = "Independent VM boot gate; keep false until login, migration, and pilot setup pass."
  type        = bool
  default     = false
}

variable "telegram_zone" {
  type    = string
  default = "us-central1-a"
}

variable "telegram_channel_ids" {
  description = "Telegram channel IDs, including canonical -100 peer IDs, scanned by each VM pass."
  type        = list(string)
  default     = []
}

locals {
  telegram_runtime_enabled = var.enable_telegram_runtime && var.telegram_import_image != null
  telegram_secret_ids = toset([
    "face-telegram-channel-id",
    "face-telegram-api-id",
    "face-telegram-api-hash",
    "face-telegram-session",
  ])
}

resource "google_secret_manager_secret" "telegram" {
  for_each  = local.telegram_secret_ids
  project   = var.project_id
  secret_id = each.value
  labels    = var.labels

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_service_account" "telegram_import" {
  project      = var.project_id
  account_id   = "face-telegram-import"
  display_name = "Telegram channel importer"
  description  = "Keyless identity for the Telegram backfill and weekly discovery VM."
}

resource "google_secret_manager_secret_iam_member" "telegram_import_secrets" {
  for_each  = google_secret_manager_secret.telegram
  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.telegram_import.member
}

resource "google_secret_manager_secret_iam_member" "telegram_import_csek" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.gcs_csek.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.telegram_import.member
}

resource "google_project_iam_member" "telegram_import_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
    "roles/logging.logWriter",
  ])
  project = var.project_id
  role    = each.value
  member  = google_service_account.telegram_import.member
}

resource "google_sql_user" "telegram_import" {
  project  = var.project_id
  instance = google_sql_database_instance.postgres.name
  name     = trimsuffix(google_service_account.telegram_import.email, ".gserviceaccount.com")
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
}

resource "google_project_iam_custom_role" "telegram_archive" {
  project     = var.project_id
  role_id     = "faceTelegramArchive"
  title       = "Telegram immutable archive"
  description = "Read and create only immutable Telegram archive objects."
  permissions = ["storage.buckets.get", "storage.objects.create", "storage.objects.get"]
}

resource "google_storage_bucket_iam_member" "telegram_archive" {
  bucket = google_storage_bucket.archive.name
  role   = google_project_iam_custom_role.telegram_archive.name
  member = google_service_account.telegram_import.member
  condition {
    title      = "Telegram archive prefix"
    expression = "resource.name == 'projects/_/buckets/${var.source_bucket_name}' || resource.name.startsWith('projects/_/buckets/${var.source_bucket_name}/objects/videos/telegram/')"
  }
}

resource "google_artifact_registry_repository_iam_member" "telegram_image_reader" {
  project    = var.project_id
  location   = google_artifact_registry_repository.worker.location
  repository = google_artifact_registry_repository.worker.name
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.telegram_import.member
}

data "google_compute_image" "telegram_cos" {
  count   = local.telegram_runtime_enabled ? 1 : 0
  family  = "cos-stable"
  project = "cos-cloud"
}

resource "google_compute_disk" "telegram_scratch" {
  count   = local.telegram_runtime_enabled ? 1 : 0
  project = var.project_id
  zone    = var.telegram_zone
  name    = "face-telegram-scratch"
  type    = "pd-balanced"
  size    = 100
  labels  = var.labels
}

resource "google_compute_instance" "telegram" {
  count                     = local.telegram_runtime_enabled ? 1 : 0
  project                   = var.project_id
  zone                      = var.telegram_zone
  name                      = "face-telegram-import"
  machine_type              = "e2-standard-4"
  allow_stopping_for_update = true
  deletion_protection       = false
  tags                      = ["face-telegram-import"]
  boot_disk {
    initialize_params {
      image = data.google_compute_image.telegram_cos[0].self_link
      size  = 30
      type  = "pd-balanced"
    }
  }
  attached_disk {
    source      = google_compute_disk.telegram_scratch[0].id
    device_name = "telegram-scratch"
    mode        = "READ_WRITE"
  }
  network_interface {
    subnetwork = google_compute_subnetwork.batch.id
    access_config {}
  }
  service_account {
    email  = google_service_account.telegram_import.email
    scopes = ["cloud-platform"]
  }
  scheduling {
    automatic_restart   = false
    on_host_maintenance = "MIGRATE"
  }
  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }
  metadata = {
    google-logging-enabled     = "true"
    google-monitoring-enabled  = "true"
    telegram-run-enabled       = tostring(var.telegram_run_enabled)
    telegram-run-mode          = "backfill"
    telegram-pilot-message-ids = ""
    telegram-image             = var.telegram_import_image
  }
  metadata_startup_script = templatefile("${path.module}/telegram_startup.sh.tftpl", {
    region       = var.region
    project      = var.project_id
    sql_instance = google_sql_database_instance.postgres.connection_name
    db_user      = google_sql_user.telegram_import.name
    db_name      = google_sql_database.app.name
    bucket       = var.source_bucket_name
    csek_secret  = google_secret_manager_secret.gcs_csek.secret_id
    principal    = var.developer_email
  })
  lifecycle {
    ignore_changes = [
      boot_disk[0].initialize_params[0].image,
      metadata["telegram-run-mode"],
      metadata["telegram-pilot-message-ids"],
    ]
  }
  depends_on = [
    google_storage_bucket_iam_member.telegram_archive,
    google_artifact_registry_repository_iam_member.telegram_image_reader,
    google_secret_manager_secret_iam_member.telegram_import_secrets,
    google_secret_manager_secret_iam_member.telegram_import_csek,
  ]
}

resource "google_service_account" "telegram_controller" {
  count        = local.telegram_runtime_enabled ? 1 : 0
  project      = var.project_id
  account_id   = "face-telegram-control"
  display_name = "Telegram VM controller"
  description  = "Starts only the gated Telegram importer VM; has no media or secret access."
}

resource "google_project_iam_custom_role" "telegram_vm_starter" {
  count       = local.telegram_runtime_enabled ? 1 : 0
  project     = var.project_id
  role_id     = "faceTelegramVmStarter"
  title       = "Telegram VM starter"
  description = "Read, set run mode, and start the Telegram importer instance."
  permissions = ["compute.instances.get", "compute.instances.setMetadata", "compute.instances.start"]
}

resource "google_project_iam_member" "telegram_controller_vm" {
  count   = local.telegram_runtime_enabled ? 1 : 0
  project = var.project_id
  role    = google_project_iam_custom_role.telegram_vm_starter[0].name
  member  = google_service_account.telegram_controller[0].member
  condition {
    title      = "Only Telegram importer VM"
    expression = "resource.type == 'compute.googleapis.com/Instance' && resource.name == 'projects/${var.project_id}/zones/${var.telegram_zone}/instances/face-telegram-import'"
  }
}

resource "google_service_account_iam_member" "telegram_controller_vm_act_as" {
  count              = local.telegram_runtime_enabled ? 1 : 0
  service_account_id = google_service_account.telegram_import.id
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.telegram_controller[0].member
}

resource "google_project_iam_member" "telegram_controller_logging" {
  count   = local.telegram_runtime_enabled ? 1 : 0
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = google_service_account.telegram_controller[0].member
}

resource "google_project_iam_custom_role" "telegram_schedule_pauser" {
  count       = local.telegram_runtime_enabled ? 1 : 0
  project     = var.project_id
  role_id     = "faceTelegramSchedulePauser"
  title       = "Telegram backfill schedule pauser"
  description = "Pause the temporary importer schedule after historical handoff."
  permissions = ["cloudscheduler.jobs.pause"]
}

resource "google_project_iam_member" "telegram_controller_pause" {
  count   = local.telegram_runtime_enabled ? 1 : 0
  project = var.project_id
  role    = google_project_iam_custom_role.telegram_schedule_pauser[0].name
  member  = google_service_account.telegram_controller[0].member
}

resource "google_project_iam_member" "telegram_controller_sql" {
  for_each = local.telegram_runtime_enabled ? toset([
    "roles/cloudsql.client", "roles/cloudsql.instanceUser"
  ]) : toset([])
  project = var.project_id
  role    = each.value
  member  = google_service_account.telegram_controller[0].member
}

resource "google_sql_user" "telegram_controller" {
  count    = local.telegram_runtime_enabled ? 1 : 0
  project  = var.project_id
  instance = google_sql_database_instance.postgres.name
  name     = trimsuffix(google_service_account.telegram_controller[0].email, ".gserviceaccount.com")
  type     = "CLOUD_IAM_SERVICE_ACCOUNT"
}

resource "google_cloud_run_v2_job" "telegram_controller" {
  for_each            = local.telegram_runtime_enabled ? toset(["backfill", "weekly"]) : toset([])
  project             = var.project_id
  location            = var.region
  name                = "face-telegram-control-${each.key}"
  deletion_protection = false
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = google_service_account.telegram_controller[0].email
      timeout         = "300s"
      max_retries     = 1
      containers {
        image   = var.telegram_import_image
        command = ["/opt/venv/bin/python"]
        args    = ["-u", "-m", "worker.telegram_controller", each.key]
        resources { limits = { cpu = "1", memory = "512Mi" } }
        env {
          name  = "FACE_PROJECT_ID"
          value = var.project_id
        }
        env {
          name  = "FACE_REGION"
          value = var.region
        }
        env {
          name  = "FACE_CLOUD_SQL_INSTANCE"
          value = google_sql_database_instance.postgres.connection_name
        }
        env {
          name  = "FACE_CLOUD_SQL_IP_TYPE"
          value = "PUBLIC"
        }
        env {
          name  = "FACE_DB_USER"
          value = google_sql_user.telegram_controller[0].name
        }
        env {
          name  = "FACE_DB_NAME"
          value = google_sql_database.app.name
        }
        env {
          name  = "FACE_TELEGRAM_ZONE"
          value = var.telegram_zone
        }
        env {
          name  = "FACE_TELEGRAM_VM"
          value = google_compute_instance.telegram[0].name
        }
        env {
          name  = "FACE_TELEGRAM_CHANNEL_IDS"
          value = join(",", var.telegram_channel_ids)
        }
      }
    }
  }
  depends_on = [google_project_iam_member.telegram_controller_sql,
    google_project_iam_member.telegram_controller_pause,
  google_service_account_iam_member.telegram_controller_vm_act_as]
}

resource "google_service_account" "telegram_scheduler" {
  count        = local.telegram_runtime_enabled ? 1 : 0
  project      = var.project_id
  account_id   = "face-telegram-schedule"
  display_name = "Telegram schedule invoker"
}

resource "google_cloud_run_v2_job_iam_member" "telegram_scheduler_invoker" {
  for_each = google_cloud_run_v2_job.telegram_controller
  project  = var.project_id
  location = var.region
  name     = each.value.name
  role     = "roles/run.invoker"
  member   = google_service_account.telegram_scheduler[0].member
}

resource "google_cloud_scheduler_job" "telegram" {
  for_each    = google_cloud_run_v2_job.telegram_controller
  project     = var.project_id
  region      = var.region
  name        = "face-telegram-${each.key}"
  description = each.key == "weekly" ? "Monday Telegram new-media scan" : "Temporary Telegram history backfill resume"
  schedule    = each.key == "weekly" ? "0 3 * * MON" : "0 * * * *"
  time_zone   = "Etc/UTC"
  paused      = false
  lifecycle {
    # The backfill controller pauses its own schedule after handoff.
    ignore_changes = [paused]
  }
  http_target {
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${each.value.name}:run"
    http_method = "POST"
    body        = base64encode("{}")
    oauth_token {
      service_account_email = google_service_account.telegram_scheduler[0].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
  depends_on = [google_cloud_run_v2_job_iam_member.telegram_scheduler_invoker]
}
