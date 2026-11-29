package com.wideharness.frontend

import androidx.datastore.preferences.core.MutablePreferences
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.booleanPreferencesKey
import androidx.datastore.preferences.core.floatPreferencesKey
import androidx.datastore.preferences.core.intPreferencesKey
import androidx.datastore.preferences.core.stringPreferencesKey
import kotlinx.serialization.json.Json
import me.rerere.ai.core.ReasoningLevel
import me.rerere.ai.provider.ProviderSetting
import me.rerere.rikkahub.data.datastore.DisplaySetting
import me.rerere.rikkahub.ui.components.ai.AssistantPickerItem
import me.rerere.rikkahub.ui.settings.DefaultModels
import me.rerere.rikkahub.ui.settings.PromptPreferences
import me.rerere.rikkahub.ui.settings.ThemePickerState

internal data class FrontendSettings(
    val display: DisplaySetting = DisplaySetting(),
    val theme: ThemePickerState = ThemePickerState(),
    val providers: List<ProviderSetting> = emptyList(),
    val models: DefaultModels = DefaultModels(),
    val prompts: PromptPreferences = PromptPreferences(),
    val autoCompress: Boolean = false,
    val compressThreshold: Float = 0.8f,
    val playbackSpeed: Float = 1f,
    val assistantId: String = "default",
    val assistants: List<AssistantPickerItem> = listOf(AssistantPickerItem("default", "默认助手")),
    val fields: Map<String, String> = emptyMap(),
    val collections: Map<String, List<String>> = emptyMap(),
)

private val settingsJson = Json {
    ignoreUnknownKeys = true
    encodeDefaults = true
}

// Like RikkaHub's SettingsFields, each entry supplies both its read and its write mapping.
private class SettingsField<T, P : Any>(
    private val key: Preferences.Key<P>,
    private val get: (FrontendSettings) -> T,
    private val set: FrontendSettings.(T) -> FrontendSettings,
    private val encode: (T) -> P?,
    private val decode: (P) -> T,
) {
    fun read(preferences: Preferences, settings: FrontendSettings): FrontendSettings =
        preferences[key]?.let { settings.set(decode(it)) } ?: settings

    fun write(preferences: MutablePreferences, settings: FrontendSettings, base: FrontendSettings?) {
        val value = get(settings)
        if (base != null && get(base) == value) return
        val encoded = encode(value)
        if (encoded == null) preferences.remove(key) else preferences[key] = encoded
    }
}

private fun <T : Any> plain(
    key: Preferences.Key<T>,
    get: (FrontendSettings) -> T,
    set: FrontendSettings.(T) -> FrontendSettings,
) = SettingsField(key, get, set, encode = { it }, decode = { it })

private inline fun <reified T> json(
    key: String,
    noinline get: (FrontendSettings) -> T,
    noinline set: FrontendSettings.(T) -> FrontendSettings,
) = SettingsField(
    stringPreferencesKey(key), get, set,
    encode = { value -> if (value == null) null else settingsJson.encodeToString<T>(value) },
    decode = { settingsJson.decodeFromString<T>(it) },
)

private fun reasoningLevel(
    key: String,
    get: (FrontendSettings) -> ReasoningLevel,
    set: FrontendSettings.(ReasoningLevel) -> FrontendSettings,
) = SettingsField(
    stringPreferencesKey(key), get, set,
    encode = { it.name },
    decode = { name -> ReasoningLevel.entries.firstOrNull { it.name == name } ?: ReasoningLevel.AUTO },
)

private val fields: List<SettingsField<*, *>> = listOf(
    json("display_setting", FrontendSettings::display) { copy(display = it) },
    plain(booleanPreferencesKey("dynamic_color"), { it.theme.dynamicColor }) { copy(theme = theme.copy(dynamicColor = it)) },
    plain(stringPreferencesKey("theme_id"), { it.theme.themeId }) { copy(theme = theme.copy(themeId = it)) },
    json("custom_themes", { it.theme.customThemes }) { copy(theme = theme.copy(customThemes = it)) },
    json("providers", FrontendSettings::providers) { copy(providers = it) },
    json("chat_model", { it.models.chatModelId }) { copy(models = models.copy(chatModelId = it)) },
    json("fast_model", { it.models.fastModelId }) { copy(models = models.copy(fastModelId = it)) },
    json("memory_model", { it.models.memoryModelId }) { copy(models = models.copy(memoryModelId = it)) },
    json("translate_model", { it.models.translateModelId }) { copy(models = models.copy(translateModelId = it)) },
    json("ocr_model", { it.models.ocrModelId }) { copy(models = models.copy(ocrModelId = it)) },
    reasoningLevel("fast_model_reasoning_level", { it.models.fastModelReasoningLevel }) {
        copy(models = models.copy(fastModelReasoningLevel = it))
    },
    reasoningLevel("memory_model_reasoning_level", { it.models.memoryModelReasoningLevel }) {
        copy(models = models.copy(memoryModelReasoningLevel = it))
    },
    plain(booleanPreferencesKey("enable_auto_title"), { it.models.enableAutoTitle }) {
        copy(models = models.copy(enableAutoTitle = it))
    },
    plain(booleanPreferencesKey("enable_suggestion"), { it.models.enableSuggestion }) {
        copy(models = models.copy(enableSuggestion = it))
    },
    plain(stringPreferencesKey("translation_prompt"), { it.prompts.translatePrompt }) {
        copy(prompts = prompts.copy(translatePrompt = it))
    },
    plain(stringPreferencesKey("title_prompt"), { it.prompts.titlePrompt }) { copy(prompts = prompts.copy(titlePrompt = it)) },
    plain(stringPreferencesKey("suggestion_prompt"), { it.prompts.suggestionPrompt }) {
        copy(prompts = prompts.copy(suggestionPrompt = it))
    },
    plain(stringPreferencesKey("ocr_prompt"), { it.prompts.ocrPrompt }) { copy(prompts = prompts.copy(ocrPrompt = it)) },
    plain(intPreferencesKey("translate_thinking_budget"), { it.prompts.translateThinkingBudget }) {
        copy(prompts = prompts.copy(translateThinkingBudget = it))
    },
    plain(booleanPreferencesKey("enable_auto_compress"), FrontendSettings::autoCompress) { copy(autoCompress = it) },
    plain(floatPreferencesKey("auto_compress_threshold"), FrontendSettings::compressThreshold) { copy(compressThreshold = it) },
    plain(floatPreferencesKey("default_tts_playback_speed"), FrontendSettings::playbackSpeed) { copy(playbackSpeed = it) },
    plain(stringPreferencesKey("select_assistant"), FrontendSettings::assistantId) { copy(assistantId = it) },
    json("assistants", FrontendSettings::assistants) { copy(assistants = it) },
    json("extension_fields", FrontendSettings::fields) { copy(fields = it) },
    json("extension_collections", FrontendSettings::collections) { copy(collections = it) },
)

internal fun Preferences.readFrontendSettings(): FrontendSettings =
    fields.fold(FrontendSettings()) { settings, field -> field.read(this, settings) }

internal fun MutablePreferences.writeFrontendSettings(settings: FrontendSettings, base: FrontendSettings?) {
    fields.forEach { it.write(this, settings, base) }
}
