// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/pages/setting/SettingPage.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ListItem
import androidx.compose.material3.MaterialShapes
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.toShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.AiMagic
import me.rerere.hugeicons.stroke.Alert01
import me.rerere.hugeicons.stroke.Book03
import me.rerere.hugeicons.stroke.Brain02
import me.rerere.hugeicons.stroke.Clapping01
import me.rerere.hugeicons.stroke.LookTop
import me.rerere.hugeicons.stroke.Moon02
import me.rerere.hugeicons.stroke.Package
import me.rerere.hugeicons.stroke.ServerStack01
import me.rerere.hugeicons.stroke.Rocket01
import me.rerere.hugeicons.stroke.Settings03
import me.rerere.hugeicons.stroke.Share04
import me.rerere.hugeicons.stroke.SmartPhone01
import me.rerere.hugeicons.stroke.Sun01
import me.rerere.hugeicons.stroke.Tiktok
import me.rerere.hugeicons.stroke.WavingHand01
import me.rerere.rikkahub.R
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.components.ui.CardGroupIcon
import me.rerere.rikkahub.ui.components.ui.ConnectedChoiceButtons
import me.rerere.rikkahub.ui.components.ui.ConnectedChoiceLabel
import me.rerere.rikkahub.ui.components.ui.permission.LocalNetworkPermissionCard
import me.rerere.rikkahub.ui.components.ui.permission.NotificationPermissionCard
import me.rerere.rikkahub.ui.components.ui.permission.rememberLocalNetworkPermissionState
import me.rerere.rikkahub.ui.components.ui.permission.rememberNotificationPermissionState
import me.rerere.rikkahub.ui.theme.ColorMode

enum class SettingsCategory {
    PREFERENCES, ASSISTANTS, EXTENSIONS, MODELS, PROVIDERS, ABOUT, QUICK_START, SHARE,
}

@Composable
fun SettingsOverview(
    colorMode: ColorMode,
    onColorModeChange: (ColorMode) -> Unit,
    onOpen: (SettingsCategory) -> Unit,
    onOpenTerminal: () -> Unit,
    modifier: Modifier = Modifier,
    needsProviderConfiguration: Boolean = false,
    showLocalNetworkPermission: Boolean = false,
    showNotificationPermission: Boolean = false,
    aboutActions: (@Composable () -> Unit)? = null,
    contentPadding: PaddingValues = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
) {
    val localNetworkPermission = if (showLocalNetworkPermission) rememberLocalNetworkPermissionState() else null
    val notificationPermission = if (showNotificationPermission) rememberNotificationPermissionState() else null
    LazyColumn(
        modifier = modifier.fillMaxSize(),
        contentPadding = contentPadding,
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        if (needsProviderConfiguration) {
            item {
                ProviderConfigWarningCard(
                    onClick = { onOpen(SettingsCategory.QUICK_START) }
                )
            }
        }

        if (localNetworkPermission?.allRequiredPermissionsGranted == false) {
            item("localNetworkPermission") {
                LocalNetworkPermissionCard(permissionState = localNetworkPermission)
            }
        }

        if (notificationPermission?.allRequiredPermissionsGranted == false) {
            item("notificationPermission") {
                NotificationPermissionCard(permissionState = notificationPermission)
            }
        }

        item("generalSettings") {
            val containerColor = MaterialTheme.colorScheme.primaryContainer
            val contentColor = MaterialTheme.colorScheme.onPrimaryContainer
            CardGroup(
                title = { Text(stringResource(R.string.setting_page_general_settings)) },
            ) {
                formItem {
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(16.dp),
                    ) {
                        CardGroupIcon(colorMode.icon(), containerColor = containerColor, contentColor = contentColor)
                        Text(stringResource(R.string.setting_page_color_mode))
                    }
                    ConnectedChoiceButtons(
                        options = ColorMode.entries,
                        selected = colorMode,
                        onSelect = onColorModeChange,
                    ) { mode, selected ->
                        ConnectedChoiceLabel(
                            text = when (mode) {
                                ColorMode.SYSTEM -> stringResource(R.string.setting_page_color_mode_system)
                                ColorMode.LIGHT -> stringResource(R.string.setting_page_color_mode_light)
                                ColorMode.DARK -> stringResource(R.string.setting_page_color_mode_dark)
                            },
                            selected = selected,
                            icon = mode.icon(),
                        )
                    }
                }
                item(
                    onClick = { onOpen(SettingsCategory.PREFERENCES) },
                    leadingContent = { CardGroupIcon(HugeIcons.Settings03, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_preferences_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_preferences)) },
                )
                item(
                    onClick = { onOpen(SettingsCategory.ASSISTANTS) },
                    leadingContent = { CardGroupIcon(HugeIcons.LookTop, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_assistant_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_assistant)) },
                )
                item(
                    onClick = { onOpen(SettingsCategory.EXTENSIONS) },
                    leadingContent = { CardGroupIcon(HugeIcons.Package, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_extensions_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_extensions)) },
                )
                item(
                    onClick = onOpenTerminal,
                    leadingContent = { CardGroupIcon(HugeIcons.ServerStack01, containerColor = containerColor, contentColor = contentColor) },
                    headlineContent = { Text(stringResource(R.string.setting_page_open_termux)) },
                )
            }
        }

        item("modelServices") {
            val containerColor = MaterialTheme.colorScheme.tertiaryContainer
            val contentColor = MaterialTheme.colorScheme.onTertiaryContainer
            CardGroup(
                title = { Text(stringResource(R.string.setting_page_model_and_services)) },
            ) {
                item(
                    onClick = { onOpen(SettingsCategory.MODELS) },
                    leadingContent = { CardGroupIcon(HugeIcons.AiMagic, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_default_model_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_default_model)) },
                )
                item(
                    onClick = { onOpen(SettingsCategory.PROVIDERS) },
                    leadingContent = { CardGroupIcon(HugeIcons.Brain02, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_providers_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_providers)) },
                )
            }
        }

        item("aboutSettings") {
            val containerColor = MaterialTheme.colorScheme.primaryContainer
            val contentColor = MaterialTheme.colorScheme.onPrimaryContainer
            CardGroup(
                title = { Text(stringResource(R.string.setting_page_about)) },
            ) {
                item(
                    onClick = { onOpen(SettingsCategory.ABOUT) },
                    leadingContent = { CardGroupIcon(HugeIcons.Clapping01, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_about_desc)) },
                    trailingContent = aboutActions,
                    headlineContent = { Text(stringResource(R.string.setting_page_about)) },
                )
                item(
                    onClick = { onOpen(SettingsCategory.QUICK_START) },
                    leadingContent = { CardGroupIcon(HugeIcons.Rocket01, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_quick_start_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_quick_start)) },
                )
                item(
                    onClick = { onOpen(SettingsCategory.SHARE) },
                    leadingContent = { CardGroupIcon(HugeIcons.Share04, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(stringResource(R.string.setting_page_share_desc)) },
                    headlineContent = { Text(stringResource(R.string.setting_page_share)) },
                )
            }
        }
    }
}

private fun ColorMode.icon(): ImageVector = when (this) {
    ColorMode.SYSTEM -> HugeIcons.SmartPhone01
    ColorMode.LIGHT -> HugeIcons.Sun01
    ColorMode.DARK -> HugeIcons.Moon02
}

@Composable
private fun ProviderConfigWarningCard(onClick: () -> Unit) {
    Surface(
        onClick = onClick,
        modifier = Modifier.fillMaxWidth(),
        shape = MaterialTheme.shapes.extraLarge,
        color = MaterialTheme.colorScheme.errorContainer,
        contentColor = MaterialTheme.colorScheme.onErrorContainer,
    ) {
        Column(
            modifier = Modifier.padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(16.dp),
            ) {
                Box(
                    modifier = Modifier
                        .size(56.dp)
                        .background(MaterialTheme.colorScheme.error, MaterialShapes.Cookie9Sided.toShape()),
                    contentAlignment = Alignment.Center,
                ) {
                    Icon(
                        imageVector = HugeIcons.Alert01,
                        contentDescription = null,
                        modifier = Modifier.size(28.dp),
                        tint = MaterialTheme.colorScheme.onError,
                    )
                }
                Column(
                    modifier = Modifier.weight(1f),
                    verticalArrangement = Arrangement.spacedBy(2.dp),
                ) {
                    Text(
                        text = stringResource(R.string.setting_page_config_api_title),
                        style = MaterialTheme.typography.titleMediumEmphasized,
                    )
                    Text(
                        text = stringResource(R.string.setting_page_config_api_desc),
                        style = MaterialTheme.typography.bodyMedium,
                    )
                }
            }
            Button(
                onClick = onClick,
                modifier = Modifier.align(Alignment.End),
                colors = ButtonDefaults.buttonColors(
                    containerColor = MaterialTheme.colorScheme.error,
                    contentColor = MaterialTheme.colorScheme.onError,
                ),
            ) {
                Text(stringResource(R.string.setting_page_config))
            }
        }
    }
}
