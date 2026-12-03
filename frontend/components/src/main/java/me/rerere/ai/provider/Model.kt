// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: ai/src/main/java/me/rerere/ai/provider/Model.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.ai.provider

import java.security.MessageDigest
import kotlinx.serialization.Serializable
import kotlinx.serialization.SerialName

@Serializable
data class Model(
    val id: ModelKey,
    val displayName: String = id.modelId,
    val type: ModelType = ModelType.CHAT,
    val inputModalities: List<Modality> = listOf(Modality.TEXT),
    val outputModalities: List<Modality> = listOf(Modality.TEXT),
    val abilities: List<ModelAbility> = emptyList(),
    val customHeaders: List<CustomHeader> = emptyList(),
    val customBodies: List<CustomBody> = emptyList(),
    val tools: Set<BuiltInTools> = emptySet(),
    val providerOverwrite: ProviderSetting? = null,
    val contextLength: Int? = null,
    val discoveredMetadata: DiscoveredModelMetadata? = null,
    val capabilities: ModelCapabilities = ModelCapabilities(),
    val capabilityScope: String? = null,
) {
    val modelId: String get() = id.modelId

    fun metadataFor(scope: String): DiscoveredModelMetadata? =
        discoveredMetadata?.takeIf { it.scope == scope }

    fun capabilitiesFor(scope: String): ModelCapabilities =
        capabilities.takeIf { capabilityScope == scope } ?: ModelCapabilities()

    fun abilitiesFor(scope: String): List<ModelAbility> {
        val configured = capabilitiesFor(scope)
        return ModelAbility.entries.filter { ability ->
            when (ability) {
                ModelAbility.TOOL -> configured.supportsToolCalls ?: (ability in abilities)
                ModelAbility.REASONING -> configured.supportsReasoning
                    ?: metadataFor(scope)?.supportsReasoning ?: (ability in abilities)
            }
        }
    }
}

@Serializable
data class ModelKey(val connectionId: String, val modelId: String)

@Serializable
data class DiscoveredModelMetadata(
    val scope: String,
    val maxInputTokens: Int? = null,
    val maxOutputTokens: Int? = null,
    val supportsReasoning: Boolean? = null,
)

@Serializable
enum class ResponsesPatchMode {
    @SerialName("function") FUNCTION,
    @SerialName("custom") CUSTOM,
    @SerialName("native") NATIVE,
    @SerialName("disabled") DISABLED,
}

@Serializable
data class ModelCapabilities(
    @SerialName("supports_tool_calls") val supportsToolCalls: Boolean? = null,
    @SerialName("supports_reasoning") val supportsReasoning: Boolean? = null,
    @SerialName("supports_parallel_tool_calls") val supportsParallelToolCalls: Boolean? = null,
    @SerialName("responses_patch_mode") val responsesPatchMode: ResponsesPatchMode = ResponsesPatchMode.FUNCTION,
    @SerialName("supports_native_shell") val supportsNativeShell: Boolean = false,
    @SerialName("supports_strict_tool_schemas") val supportsStrictToolSchemas: Boolean = false,
    @SerialName("supports_tool_output_schema") val supportsToolOutputSchema: Boolean = false,
    @SerialName("supports_encrypted_reasoning") val supportsEncryptedReasoning: Boolean = false,
    @SerialName("supports_image_detail_original") val supportsImageDetailOriginal: Boolean = false,
    @SerialName("reasoning_efforts") val reasoningEfforts: List<String>? = null,
    @SerialName("default_reasoning_effort") val defaultReasoningEffort: String? = null,
)

fun ProviderSetting.ApiKey.modelApiKey(): String =
    apiKey.split(Regex("[\\s,]+")).firstOrNull { it.isNotBlank() }.orEmpty()

fun ProviderSetting.ApiKey.modelMetadataScope(): String {
    val route = when (this) {
        is ProviderSetting.OpenAI -> if (useResponseApi) "responses" else "chat_completions"
        is ProviderSetting.Claude -> "anthropic_messages"
        is ProviderSetting.Google -> "gemini:$vertexAI:$useInteractionsApi"
    }
    val parts = listOf(id.toString(), route, baseUrl.trim().trimEnd('/'), modelApiKey()) +
        customHeaders.filter { it.name.isNotBlank() }.flatMap { listOf(it.name.trim().lowercase(), it.value) }
    val bytes = parts.joinToString("") { "${it.length}:$it" }.encodeToByteArray()
    return MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it.toInt() and 0xff) }
}

data class ModelProvider(
    val id: String,
    val name: String,
    val models: List<Model>,
    val enabled: Boolean = true,
)

/**
 * 按空格分隔的关键词筛选模型：忽略大小写，每个关键词都要命中模型 ID 或显示名称的一部分，
 * 关键词之间不要求顺序。没有关键词时返回原列表。
 */
fun List<Model>.filterByKeywords(query: String): List<Model> {
    val keywords = query.split(" ").filter { it.isNotBlank() }
    if (keywords.isEmpty()) return this
    return filter { model ->
        keywords.all { keyword ->
            model.modelId.contains(keyword, ignoreCase = true) ||
                model.displayName.contains(keyword, ignoreCase = true)
        }
    }
}

@Serializable
enum class ModelType {
    CHAT,
    IMAGE,
    EMBEDDING,
}

@Serializable
enum class Modality {
    TEXT,
    IMAGE,
}

@Serializable
enum class ModelAbility {
    TOOL,
    REASONING,
}

@Serializable
sealed class BuiltInTools {
    // https://ai.google.dev/gemini-api/docs/google-search?hl=zh-cn
    @Serializable
    @SerialName("search")
    data object Search : BuiltInTools()

    // https://ai.google.dev/gemini-api/docs/url-context?hl=zh-cn
    @Serializable
    @SerialName("url_context")
    data object UrlContext : BuiltInTools()

    @Serializable
    @SerialName("image_generation")
    data object ImageGeneration : BuiltInTools()
}
