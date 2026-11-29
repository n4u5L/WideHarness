package com.wideharness.frontend

import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import me.rerere.ai.provider.ProviderModelCatalog
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.settings.AboutSettings
import me.rerere.rikkahub.ui.settings.AppearanceSettings
import me.rerere.rikkahub.ui.settings.GeneralSettings
import me.rerere.rikkahub.ui.settings.ModelSettingsTabs
import me.rerere.rikkahub.ui.settings.NotificationSettings
import me.rerere.rikkahub.ui.settings.PreferenceCategories
import me.rerere.rikkahub.ui.settings.PreferenceCategory
import me.rerere.rikkahub.ui.settings.ProviderCatalogSettings
import me.rerere.rikkahub.ui.settings.ProviderSettings
import me.rerere.rikkahub.ui.settings.SettingsCategory
import me.rerere.rikkahub.ui.settings.SettingsOverview
import me.rerere.rikkahub.ui.settings.ThemePickerSettings
import me.rerere.rikkahub.ui.settings.ThemePreferences

private val providerModelCatalog = ProviderModelCatalog()

@Composable
internal fun SettingsPage(state: FrontendState, navigation: Navigation, screen: Screen, onOpenTerminal: () -> Unit) {
    val destination = screen.destination
    Page(destination, navigation::back) {
        when (destination) {
            Destination.Setting -> SettingsOverview(state.colorMode, state::saveColorMode, onOpen = { category ->
                navigation.open(when (category) {
                    SettingsCategory.PREFERENCES -> Destination.SettingPreferences
                    SettingsCategory.ASSISTANTS -> Destination.Assistant
                    SettingsCategory.EXTENSIONS -> Destination.Extensions
                    SettingsCategory.MODELS -> Destination.SettingModels
                    SettingsCategory.PROVIDERS -> Destination.SettingProvider
                    SettingsCategory.ABOUT -> Destination.SettingAbout
                    SettingsCategory.QUICK_START -> Destination.QuickStart
                    SettingsCategory.SHARE -> Destination.ShareHandler
                })
            }, onOpenTerminal = onOpenTerminal, needsProviderConfiguration = state.backendModelConfig() == null)
            Destination.SettingPreferences -> PreferenceCategories(onOpen = { category ->
                navigation.open(when (category) {
                    PreferenceCategory.THEME -> Destination.SettingPreferencesTheme
                    PreferenceCategory.NOTIFICATIONS -> Destination.SettingPreferencesNotification
                    PreferenceCategory.GENERAL -> Destination.SettingPreferencesGeneral
                    PreferenceCategory.APPEARANCE -> Destination.SettingPreferencesUI
                })
            })
            Destination.SettingPreferencesTheme -> ThemePreferences(
                state.theme.dynamicColor, state.amoled,
                onDynamicColorChange = { state.saveTheme(state.theme.copy(dynamicColor = it)) },
                onAmoledDarkModeChange = state::saveAmoled,
                onOpenThemePicker = { navigation.open(Destination.SettingTheme) },
            )
            Destination.SettingTheme -> ThemePickerSettings(state.theme, { state.saveTheme(it(state.theme)) })
            Destination.SettingPreferencesNotification -> NotificationSettings(state.display, true, state::saveDisplay)
            Destination.SettingPreferencesGeneral -> GeneralSettings(
                state.display, state.autoCompress, state.compressThreshold, state.playbackSpeed,
                state::saveDisplay, state::saveAutoCompress, state::saveCompressThreshold, state::savePlaybackSpeed,
            )
            Destination.SettingPreferencesUI -> AppearanceSettings(state.display, state::saveDisplay)
            Destination.SettingProvider -> ProviderCatalogSettings(
                state.providers, { state.saveProviders(it(state.providers)) },
                { navigation.open(Destination.SettingProviderDetail, it.toString()) },
            )
            Destination.SettingProviderDetail -> {
                val provider = state.providers.firstOrNull { it.id.toString() == screen.itemId }
                if (provider == null) EmptyPage("找不到模型供应商") else ProviderSettings(
                    provider = provider,
                    onEdit = { edited -> state.saveProviders(state.providers.map { if (it.id == edited.id) edited else it }) },
                    onDelete = {
                        state.saveProviders(state.providers.filterNot { it.id == provider.id })
                        navigation.back()
                    },
                    listModels = providerModelCatalog::listModels,
                )
            }
            Destination.SettingModels -> ModelSettingsTabs(state.models, state.prompts, state.modelProviders,
                state::updateModels, state::updatePrompts)
            Destination.SettingAbout -> AboutSettings("WideHarness", "0.1.0", license = "AGPL-3.0",
                onOpenDiagnostics = { navigation.open(Destination.Debug) })
            Destination.QuickStart -> PageColumn {
                HeadingCard("配置你的 AI 助手", "先添加供应商和聊天模型，再开始对话。")
                RouteGroup("开始配置", navigation,
                    Destination.SettingProvider to "选择供应商并添加模型",
                    Destination.SettingModels to "选择默认聊天模型",
                    Destination.Assistant to "设置助手的提示词和工具",
                )
            }
            Destination.Debug -> PageColumn {
                HeadingCard("运行状态", "WideHarness · Termux 后端")
                CardGroup(title = { Text("Termux 后端") }) {
                    item { Text(if (state.backendConnected) "已收到对话事件" else "等待首次对话") }
                }
                CardGroup { item { Text("已保存的对话 · ${state.conversations.size}") } }
            }
            else -> error("Unexpected settings destination: $destination")
        }
    }
}
