// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: ai/src/main/java/me/rerere/ai/core/MessageRole.kt

package me.rerere.ai.core

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
enum class MessageRole {
    @SerialName("system")
    SYSTEM,

    @SerialName("user")
    USER,

    @SerialName("assistant")
    ASSISTANT,

    @SerialName("tool")
    TOOL,
    ;

    companion object {
        // 宽松匹配 role 字符串，部分中转会返回空字符串或非标准值，匹配不到时返回 null
        fun fromValueOrNull(value: String?): MessageRole? = entries.firstOrNull { it.name.equals(value, ignoreCase = true) }
    }
}
