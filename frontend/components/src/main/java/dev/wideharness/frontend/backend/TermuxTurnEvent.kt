package dev.wideharness.frontend.backend

import kotlinx.serialization.ExperimentalSerializationApi
import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonClassDiscriminator
import kotlinx.serialization.json.JsonElement
import me.rerere.ai.core.GenerationStats
import me.rerere.ai.ui.UIMessage
import me.rerere.ai.ui.UIMessagePart

/** Events published by TermuxBackend. A host passes the events from its transport to [decode]. */
@Serializable
@OptIn(ExperimentalSerializationApi::class)
@JsonClassDiscriminator("event")
sealed interface TermuxTurnEvent {
    val threadId: String
    val turnId: String
    val assistantId: String? get() = null

    @Serializable
    @SerialName("turn_started")
    data class Started(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("user_message_appended")
    data class UserMessageAppended(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        @SerialName("message_id") val messageId: String,
        val text: String,
        val display: UIMessage? = null,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("assistant_text_delta")
    data class AssistantTextDelta(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        @SerialName("message_id") val messageId: String,
        val text: String,
        @SerialName("assistant_id") override val assistantId: String? = null,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("assistant_text_reset")
    data class AssistantTextReset(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        @SerialName("message_id") val messageId: String,
        @SerialName("assistant_id") override val assistantId: String? = null,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("assistant_message")
    data class AssistantMessage(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        @SerialName("message_id") val messageId: String? = null,
        val text: String,
        val phase: Phase,
        @SerialName("assistant_id") override val assistantId: String? = null,
    ) : TermuxTurnEvent {
        fun content() = UIMessagePart.Text(text)

        @Serializable
        enum class Phase {
            @SerialName("commentary") COMMENTARY,
            @SerialName("partial_answer") PARTIAL_ANSWER,
            @SerialName("final_answer") FINAL_ANSWER,
        }
    }

    sealed interface Tool : TermuxTurnEvent {
        val callId: String
        val deliveryId: String?
        val name: String
        val namespace: String?

        /** Call and result events share the delivery ID when the provider can redeliver a call. */
        val displayId: String get() = deliveryId ?: callId
        val qualifiedName: String get() = namespace?.let { "$it.$name" } ?: name
    }

    @Serializable
    @SerialName("tool_call")
    data class ToolCall(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        @SerialName("call_id") override val callId: String,
        @SerialName("delivery_id") override val deliveryId: String? = null,
        override val name: String,
        override val namespace: String? = null,
        val arguments: String = "",
        @SerialName("assistant_id") override val assistantId: String? = null,
    ) : Tool {
        fun content() = UIMessagePart.Tool(toolCallId = displayId, toolName = qualifiedName, input = arguments)
    }

    @Serializable
    @SerialName("tool_output")
    data class ToolOutput(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        @SerialName("call_id") override val callId: String,
        @SerialName("delivery_id") override val deliveryId: String? = null,
        override val name: String,
        override val namespace: String? = null,
        val result: JsonElement,
        @SerialName("assistant_id") override val assistantId: String? = null,
        @SerialName("image_url") val imageUrl: String? = null,
    ) : Tool {
        fun content() = UIMessagePart.Tool(
            toolCallId = displayId,
            toolName = qualifiedName,
            input = "",
            output = buildList {
                add(UIMessagePart.Text(result.toString()))
                imageUrl?.let { add(UIMessagePart.Image(it)) }
            },
        )
    }

    @Serializable
    @SerialName("response_end")
    data class ResponseEnd(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        val status: String,
        @SerialName("assistant_id") override val assistantId: String? = null,
        val stats: GenerationStats? = null,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("turn_completed")
    data class Completed(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        val text: String,
        @SerialName("response_count") val responseCount: Int? = null,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("turn_cancelled")
    data class Cancelled(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("turn_failed")
    data class Failed(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
        val error: String,
        val status: Int? = null,
        val code: String? = null,
        @SerialName("outcome_unknown") val outcomeUnknown: Boolean = false,
        val reason: String? = null,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("turn_settlement_unknown")
    data class SettlementUnknown(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
    ) : TermuxTurnEvent

    @Serializable
    @SerialName("turn_cleanup_finished")
    data class CleanupFinished(
        @SerialName("thread_id") override val threadId: String,
        @SerialName("turn_id") override val turnId: String,
    ) : TermuxTurnEvent

    companion object {
        private val json = Json {
            ignoreUnknownKeys = true
        }

        fun decode(payload: String): TermuxTurnEvent = json.decodeFromString(payload)
    }
}
