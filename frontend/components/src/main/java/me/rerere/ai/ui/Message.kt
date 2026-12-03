// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: ai/src/main/java/me/rerere/ai/ui/Message.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.ai.ui

import me.rerere.ai.provider.ModelKey
import kotlin.uuid.Uuid
import kotlinx.datetime.LocalDateTime
import kotlinx.datetime.TimeZone
import kotlinx.datetime.toLocalDateTime
import kotlinx.serialization.Serializable
import kotlinx.serialization.Transient
import me.rerere.ai.core.MessageRole
import me.rerere.ai.core.GenerationStats
import me.rerere.ai.core.TokenUsage
import me.rerere.ai.provider.Model
import kotlin.time.Clock

// 公共消息抽象, 具体的Provider实现会转换为API接口需要的DTO
@Serializable
data class UIMessage(
    val id: String = Uuid.random().toString(),
    val role: MessageRole,
    val parts: List<UIMessagePart>,
    val annotations: List<UIMessageAnnotation> = emptyList(),
    val createdAt: LocalDateTime = Clock.System.now()
        .toLocalDateTime(TimeZone.currentSystemDefault()),
    val finishedAt: LocalDateTime? = null,
    val modelId: ModelKey? = null,
    // 模型名称的快照：modelId 指向的模型被删除后，靠它继续显示这条消息由谁生成
    val modelSnapshot: ModelSnapshot? = null,
    val usage: TokenUsage? = null,
    // 模型实际生成耗时（各步从首个 chunk 到响应结束的累计），不含首 token 延迟、工具执行和审批等待
    val generationTimeMs: Long? = null,
    // 最后一次请求自己的 usage；usage 是多步累计值，看上下文占用和缓存命中要用这个
    val lastUsage: TokenUsage? = null,
    // 这条消息累计请求了多少次模型（多轮工具调用共用同一条消息）
    val stepCount: Int? = null,
    val translation: String? = null,
    // 压缩检查点：此消息是它之前全部历史的摘要，组装请求时从最后一个检查点开始取
    val isContextCheckpoint: Boolean = false,
    // 请求期间生成的内部消息；该标记仅在内存中使用
    @Transient
    val isSynthetic: Boolean = false,
    @Transient
    val generationStats: GenerationStats? = null,
) {
    fun summaryAsText(maxLength: Int = Int.MAX_VALUE): String {
        val text = "[${role.name}]: " + parts.joinToString(separator = "\n") { part ->
            when (part) {
                is UIMessagePart.Text -> part.text
                else -> ""
            }
        }
        return if (text.length > maxLength) text.take(maxLength) + "..." else text
    }

    fun toText() = parts.joinToString(separator = "\n") { part ->
        when (part) {
            is UIMessagePart.Text -> part.text
            else -> ""
        }
    }

    /**
     * 只有 [UIMessagePart.Notice]，没有用户或模型说的话。
     * user 消息这样是运行时事件单独开了一轮，助手消息这样是取走通知后回复还没出来或失败了。
     */
    val isNoticeOnly: Boolean
        get() = parts.isNotEmpty() && parts.all { it is UIMessagePart.Notice }

    fun getTools() = parts.filterIsInstance<UIMessagePart.Tool>()

    fun isValidToUpload() = parts.any { part ->
        when (part) {
            is UIMessagePart.Text -> part.text.isNotBlank()
            is UIMessagePart.Image -> part.url.isNotBlank()
            is UIMessagePart.Video -> part.url.isNotBlank()
            is UIMessagePart.Audio -> part.url.isNotBlank()
            is UIMessagePart.Document -> part.url.isNotBlank()
            is UIMessagePart.Reasoning -> part.reasoning.isNotBlank()
            else -> true
        }
    }

    inline fun <reified P : UIMessagePart> hasPart(): Boolean {
        return parts.any {
            it is P
        }
    }

    fun hasBase64Part(): Boolean = parts.any {
        it is UIMessagePart.Image && it.url.startsWith("data:")
    }

    /**
     * 最后一次请求的 usage
     *
     * 没有 [lastUsage] 的旧消息退回用 [usage]：多步消息的 usage 是累计值，会比实际偏大。
     */
    fun lastRequestUsage(): TokenUsage? = lastUsage ?: usage

    /** 最后一次请求结束时的上下文占用（prompt + completion） */
    fun contextTokens(): Int? = lastRequestUsage()?.let { it.promptTokens + it.completionTokens }

    /**
     * 用快照还原出一个只用于展示名称和图标的 [Model]
     *
     * 仅在按 [modelId] 查不到模型时使用；其余字段都是默认值，不能拿它发起请求。
     */
    fun snapshotModel(): Model? {
        val id = modelId ?: return null
        val snapshot = modelSnapshot ?: return null
        return Model(displayName = snapshot.displayName, id = id)
    }

    companion object {
        fun system(prompt: String) = UIMessage(
            role = MessageRole.SYSTEM,
            parts = listOf(UIMessagePart.Text(prompt))
        )

        fun user(prompt: String) = UIMessage(
            role = MessageRole.USER,
            parts = listOf(UIMessagePart.Text(prompt))
        )

        fun assistant(prompt: String) = UIMessage(
            role = MessageRole.ASSISTANT,
            parts = listOf(UIMessagePart.Text(prompt))
        )
    }
}

/**
 * 消息上保存的模型名称快照, 对应 [Model.modelId] 与 [Model.displayName]
 */
@Serializable
data class ModelSnapshot(
    val modelId: String,
    val displayName: String,
)

/**
 * 判断这个消息是否有有任何用户**可输入内容**
 *
 * 例如: 文本，图片, 文档
 */
fun List<UIMessagePart>.isEmptyInputMessage(): Boolean {
    if (this.isEmpty()) return true
    return this.all { message ->
        when (message) {
            is UIMessagePart.Text -> message.text.isBlank()
            is UIMessagePart.Image -> message.url.isBlank()
            is UIMessagePart.Document -> message.url.isBlank()
            is UIMessagePart.Video -> message.url.isBlank()
            is UIMessagePart.Audio -> message.url.isBlank()
            else -> true
        }
    }
}

/**
 * 判断这个消息在UI上是否显示任何内容
 */
fun List<UIMessagePart>.isEmptyUIMessage(): Boolean {
    if (this.isEmpty()) return true
    return this.all { message ->
        when (message) {
            is UIMessagePart.Text -> message.text.isBlank()
            is UIMessagePart.Image -> message.url.isBlank()
            is UIMessagePart.Document -> message.url.isBlank()
            is UIMessagePart.Reasoning -> message.reasoning.isBlank()
            is UIMessagePart.Video -> message.url.isBlank()
            is UIMessagePart.Audio -> message.url.isBlank()
            is UIMessagePart.Tool,
            is UIMessagePart.ServerTool,
            is UIMessagePart.Notice,
            -> false
            else -> true
        }
    }
}
