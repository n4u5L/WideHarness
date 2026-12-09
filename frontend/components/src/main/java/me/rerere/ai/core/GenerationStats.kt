package me.rerere.ai.core

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
data class GenerationStats(
    val revision: Long = 0,
    val steps: Int = 0,
    val last: Counts? = null,
    val total: Counts? = null,
    @SerialName("first_text_ns") val firstTextNs: Long? = null,
    @SerialName("output_window_ns") val outputWindowNs: Long? = null,
    @SerialName("timed_output_tokens") val timedOutputTokens: Long? = null,
) {
    @Serializable
    data class Counts(
        @SerialName("input_tokens") val input: Long? = null,
        @SerialName("output_tokens") val output: Long? = null,
        @SerialName("cached_tokens") val cached: Long? = null,
        @SerialName("total_tokens") val total: Long? = null,
    ) {
        val context: Long? get() = if (input != null && output != null) input + output else null
    }
}
