resource "google_monitoring_alert_policy" "telegram_vm_error" {
  count                 = local.telegram_runtime_enabled ? 1 : 0
  project               = var.project_id
  display_name          = "Telegram importer VM error"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.face_batch_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = "Telegram importer startup or runtime emitted an error"
    condition_matched_log {
      filter = <<-EOT
        resource.type="gce_instance"
        labels.instance_name="face-telegram-import"
        ((severity>=ERROR AND NOT jsonPayload.message:"Error watching metadata: context canceled") OR
         jsonPayload.message:"transient_failure" OR
         jsonPayload.message:"low_disk" OR
         jsonPayload.message:"Traceback")
      EOT
    }
  }

  alert_strategy {
    auto_close = "86400s"
    notification_rate_limit {
      period = "300s"
    }
  }

  depends_on = [google_project_service.apis["monitoring.googleapis.com"]]
}

resource "google_monitoring_alert_policy" "telegram_session_revoked" {
  count                 = local.telegram_runtime_enabled ? 1 : 0
  project               = var.project_id
  display_name          = "Telegram user session revoked"
  combiner              = "OR"
  severity              = "CRITICAL"
  notification_channels = local.face_batch_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = "Telegram importer rejected its saved user session"
    condition_matched_log {
      filter = <<-EOT
        resource.type="gce_instance"
        labels.instance_name="face-telegram-import"
        jsonPayload.message:"Telegram user session is revoked"
      EOT
    }
  }

  alert_strategy {
    auto_close = "86400s"
    notification_rate_limit {
      period = "3600s"
    }
  }

  depends_on = [google_project_service.apis["monitoring.googleapis.com"]]
}

resource "google_monitoring_alert_policy" "telegram_controller_error" {
  count                 = local.telegram_runtime_enabled ? 1 : 0
  project               = var.project_id
  display_name          = "Telegram VM controller error"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.face_batch_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = "Telegram controller job emitted an error"
    condition_matched_log {
      filter = <<-EOT
        resource.type="cloud_run_job"
        resource.labels.job_name=("face-telegram-control-backfill" OR "face-telegram-control-weekly")
        severity>=ERROR
      EOT
    }
  }

  alert_strategy {
    auto_close = "86400s"
    notification_rate_limit {
      period = "300s"
    }
  }

  depends_on = [google_project_service.apis["monitoring.googleapis.com"]]
}

resource "google_monitoring_alert_policy" "telegram_backfill_stalled" {
  count                 = local.telegram_runtime_enabled ? 1 : 0
  project               = var.project_id
  display_name          = "Telegram historical backfill stalled for 24 hours"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.face_batch_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = "Due Telegram media has no queue handoff for 24 hours"
    condition_matched_log {
      filter = <<-EOT
        resource.type="cloud_run_job"
        resource.labels.job_name="face-telegram-control-backfill"
        textPayload:"telegram_backfill_stalled"
      EOT
    }
  }

  alert_strategy {
    auto_close = "86400s"
    notification_rate_limit {
      period = "86400s"
    }
  }

  depends_on = [google_project_service.apis["monitoring.googleapis.com"]]
}

resource "google_monitoring_alert_policy" "telegram_vm_overdue" {
  count                 = local.telegram_runtime_enabled ? 1 : 0
  project               = var.project_id
  display_name          = "Telegram importer VM running over six days"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.face_batch_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = "Telegram importer VM exceeded its run deadline"
    condition_threshold {
      filter          = "resource.type=\"gce_instance\" AND metric.type=\"compute.googleapis.com/instance/uptime_total\" AND metric.labels.instance_name=\"face-telegram-import\""
      comparison      = "COMPARISON_GT"
      threshold_value = 518400
      duration        = "0s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  depends_on = [google_project_service.apis["monitoring.googleapis.com"]]
}

resource "google_monitoring_alert_policy" "telegram_disk_full" {
  count                 = local.telegram_runtime_enabled ? 1 : 0
  project               = var.project_id
  display_name          = "Telegram importer VM disk over 80 percent"
  combiner              = "OR"
  severity              = "WARNING"
  notification_channels = local.face_batch_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = "Telegram importer VM disk usage exceeded 80 percent"
    condition_matched_log {
      filter = <<-EOT
        resource.type="gce_instance"
        labels.instance_name="face-telegram-import"
        jsonPayload.message:"telegram_scratch_disk_high"
      EOT
    }
  }

  alert_strategy {
    auto_close = "86400s"
    notification_rate_limit {
      period = "3600s"
    }
  }

  depends_on = [google_project_service.apis["monitoring.googleapis.com"]]
}
