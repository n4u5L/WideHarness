// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/ui/BackupReminderCard.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ui

import me.rerere.rikkahub.data.datastore.BackupReminderConfig
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Card
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Cancel01
import me.rerere.hugeicons.stroke.DatabaseRestore
import me.rerere.rikkahub.R

@Composable
fun BackupReminderCard(
    config: BackupReminderConfig,
    onClick: () -> Unit,
) {
    var dismissed by remember(config) { mutableStateOf(false) }

    val isDue = config.enabled &&
        (System.currentTimeMillis() - config.lastBackupTime) > config.intervalDays * 24L * 60 * 60 * 1000

    if (!isDue || dismissed) return

    Card(onClick = onClick) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 12.dp, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Icon(
                imageVector = HugeIcons.DatabaseRestore,
                contentDescription = null,
                modifier = Modifier.size(20.dp),
                tint = MaterialTheme.colorScheme.primary,
            )
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = stringResource(R.string.backup_page_reminder_title),
                    style = MaterialTheme.typography.titleSmall,
                    color = MaterialTheme.colorScheme.primary,
                )
                val lastBackupText = if (config.lastBackupTime == 0L) {
                    stringResource(R.string.backup_page_reminder_never_backed_up)
                } else {
                    val days = (System.currentTimeMillis() - config.lastBackupTime) / (24L * 60 * 60 * 1000)
                    stringResource(R.string.backup_page_reminder_last_days, days)
                }
                Text(
                    text = lastBackupText,
                    style = MaterialTheme.typography.bodySmall,
                )
            }
            IconButton(
                onClick = { dismissed = true },
                modifier = Modifier.size(32.dp),
            ) {
                Icon(
                    imageVector = HugeIcons.Cancel01,
                    contentDescription = stringResource(R.string.backup_page_reminder_dismiss),
                    modifier = Modifier.size(16.dp),
                )
            }
        }
    }
}
