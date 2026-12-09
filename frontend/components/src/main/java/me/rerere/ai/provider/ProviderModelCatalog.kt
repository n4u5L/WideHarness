package me.rerere.ai.provider

import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.intOrNull
import okhttp3.Call
import okhttp3.Callback
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response

class ProviderModelCatalog(private val client: Call.Factory = defaultClient) {
    suspend fun listModels(provider: ProviderSetting): List<Model> {
        val setting = provider as? ProviderSetting.ApiKey
            ?: error("账号登录供应商暂不支持在线获取模型，请手动添加模型。")
        if (setting is ProviderSetting.Google && setting.vertexAI) {
            error("Vertex AI 暂不支持在线获取模型，请手动添加模型。")
        }

        val root = setting.baseUrl.trim().trimEnd('/').toHttpUrlOrNull()
            ?.takeIf { it.username.isEmpty() && it.password.isEmpty() && it.query == null && it.fragment == null }
            ?: error("请填写有效的供应商 API 地址。")
        val endpoint = root.newBuilder().addPathSegment("models").apply {
            if (setting is ProviderSetting.Google) addQueryParameter("pageSize", "100")
        }.build()
        val apiKey = setting.modelApiKey().ifEmpty { null }
        val scope = setting.modelMetadataScope()
        val request = Request.Builder().header("Accept", "application/json")
        when (setting) {
            is ProviderSetting.OpenAI -> apiKey?.let { request.header("Authorization", "Bearer $it") }
            is ProviderSetting.Claude -> {
                request.header("anthropic-version", "2023-06-01")
                apiKey?.let { request.header("x-api-key", it) }
            }
            is ProviderSetting.Google -> apiKey?.let { request.header("x-goog-api-key", it) }
        }
        setting.customHeaders.filter { it.name.isNotBlank() }.forEach {
            request.header(it.name.trim(), it.value)
        }

        val models = mutableListOf<Model>()
        val seenCursors = mutableSetOf<String>()
        var cursor: String? = null
        repeat(100) {
            val url = endpoint.newBuilder().apply {
                cursor?.let { addQueryParameter(if (setting is ProviderSetting.Google) "pageToken" else "after_id", it) }
            }.build()
            val page = fetchPage(request.url(url).build())
            val rows = page[if (setting is ProviderSetting.Google) "models" else "data"] as? JsonArray
                ?: throw IOException("供应商返回了无效的模型列表。")
            models += rows.mapNotNull { (it as? JsonObject)?.toModel(setting, scope) }
            val nextCursor = when (setting) {
                is ProviderSetting.Google -> page.text("nextPageToken")
                is ProviderSetting.Claude -> if ((page["has_more"] as? JsonPrimitive)?.booleanOrNull == true) {
                    page.text("last_id") ?: throw IOException("供应商没有返回下一页的模型游标。")
                } else null
                is ProviderSetting.OpenAI -> null
            } ?: return models
            if (!seenCursors.add(nextCursor)) throw IOException("供应商返回了重复的模型分页游标。")
            cursor = nextCursor
        }
        throw IOException("供应商返回的模型分页过多。")
    }

    private fun JsonObject.toModel(provider: ProviderSetting.ApiKey, scope: String): Model? {
        val isGoogle = provider is ProviderSetting.Google
        val id = (if (isGoogle) text("name")?.removePrefix("models/") else text("id"))
            ?.takeIf { it.isNotBlank() } ?: return null
        val type = if (isGoogle) {
            when (val methods = get("supportedGenerationMethods")) {
                // Some Gemini gateways omit capability metadata for otherwise usable models.
                null, JsonNull -> ModelType.CHAT
                is JsonArray -> when {
                    JsonPrimitive("generateContent") in methods -> ModelType.CHAT
                    JsonPrimitive("embedContent") in methods -> ModelType.EMBEDDING
                    else -> return null
                }
                else -> return null
            }
        } else ModelType.CHAT
        val name = if (isGoogle) text("displayName") else text("display_name")
        val metadata = if (isGoogle) DiscoveredModelMetadata(
            scope = scope,
            maxInputTokens = positiveInt("inputTokenLimit"),
            maxOutputTokens = positiveInt("outputTokenLimit"),
            supportsReasoning = (get("thinking") as? JsonPrimitive)?.booleanOrNull,
        ) else null
        return Model(id = ModelKey(provider.id.toString(), id), displayName = name ?: id, type = type,
            discoveredMetadata = metadata)
    }

    private suspend fun fetchPage(request: Request): JsonObject = suspendCancellableCoroutine { continuation ->
        val call = client.newCall(request)
        continuation.invokeOnCancellation { call.cancel() }
        call.enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                continuation.resumeWithException(e)
            }

            override fun onResponse(call: Call, response: Response) {
                continuation.resumeWith(runCatching {
                    response.use {
                        if (!it.isSuccessful) throw IOException("获取模型失败（HTTP ${it.code}）")
                        Json.parseToJsonElement(it.body.string()) as? JsonObject
                            ?: throw IOException("供应商返回了无效的模型列表。")
                    }
                })
            }
        })
    }

    private fun JsonObject.text(key: String): String? =
        (get(key) as? JsonPrimitive)?.takeIf { it.isString }?.content?.takeIf { it.isNotBlank() }

    private fun JsonObject.positiveInt(key: String): Int? =
        (get(key) as? JsonPrimitive)?.intOrNull?.takeIf { it > 0 }

    private companion object {
        val defaultClient = OkHttpClient.Builder()
            .callTimeout(20, TimeUnit.SECONDS)
            .followRedirects(false)
            .build()
    }
}
