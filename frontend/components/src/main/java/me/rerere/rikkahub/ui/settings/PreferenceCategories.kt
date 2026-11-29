// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/pages/setting/SettingPreferencesPage.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Notification01
import me.rerere.hugeicons.stroke.PaintBoard
import me.rerere.hugeicons.stroke.Settings03
import me.rerere.hugeicons.stroke.Sun01
import me.rerere.rikkahub.R
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.components.ui.CardGroupIcon

enum class PreferenceCategory { THEME, NOTIFICATIONS, GENERAL, APPEARANCE }

@Composable
fun PreferenceCategories(
    onOpen: (PreferenceCategory) -> Unit,
    modifier: Modifier = Modifier,
    contentPadding: PaddingValues = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
) {

    LazyColumn(
        modifier = modifier.fillMaxSize(),
        contentPadding = contentPadding,
        verticalArrangement = Arrangement.spacedBy(16.dp)
    ) {
        item {
            val containerColor = MaterialTheme.colorScheme.primaryContainer
            val contentColor = MaterialTheme.colorScheme.onPrimaryContainer
            CardGroup {
                item(
                    onClick = { onOpen(PreferenceCategory.THEME) },
                    leadingContent = { CardGroupIcon(HugeIcons.Sun01, containerColor = containerColor, contentColor = contentColor) },
                    headlineContent = { Text(stringResource(R.string.setting_page_preferences_theme)) },
                    supportingContent = { Text(stringResource(R.string.setting_page_preferences_theme_desc)) },
                )
                item(
                    onClick = { onOpen(PreferenceCategory.NOTIFICATIONS) },
                    leadingContent = { CardGroupIcon(HugeIcons.Notification01, containerColor = containerColor, contentColor = contentColor) },
                    headlineContent = { Text(stringResource(R.string.setting_page_preferences_notification)) },
                    supportingContent = { Text(stringResource(R.string.setting_page_preferences_notification_desc)) },
                )
                item(
                    onClick = { onOpen(PreferenceCategory.GENERAL) },
                    leadingContent = { CardGroupIcon(HugeIcons.Settings03, containerColor = containerColor, contentColor = contentColor) },
                    headlineContent = { Text(stringResource(R.string.setting_page_preferences_general)) },
                    supportingContent = { Text(stringResource(R.string.setting_page_preferences_general_desc)) },
                )
                item(
                    onClick = { onOpen(PreferenceCategory.APPEARANCE) },
                    leadingContent = { CardGroupIcon(HugeIcons.PaintBoard, containerColor = containerColor, contentColor = contentColor) },
                    headlineContent = { Text(stringResource(R.string.setting_page_preferences_ui)) },
                    supportingContent = { Text(stringResource(R.string.setting_page_preferences_ui_desc)) },
                )
            }
        }
    }
}
