// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/data/datastore/Settings.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.data.datastore

import kotlinx.serialization.Serializable

@Serializable
data class BackupReminderConfig(
    val enabled: Boolean = false,
    val intervalDays: Int = 7,
    val lastBackupTime: Long = 0L,
)
