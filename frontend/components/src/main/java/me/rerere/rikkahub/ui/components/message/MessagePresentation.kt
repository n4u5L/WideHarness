// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/data/model/Conversation.kt
// Upstream: app/src/main/java/me/rerere/rikkahub/data/model/Assistant.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.message

import me.rerere.ai.ui.UIMessage
import me.rerere.rikkahub.data.model.Avatar

data class MessageNode(
    val messages: List<UIMessage>,
    val selectIndex: Int = 0,
) {
    init {
        require(selectIndex in messages.indices)
    }
}

data class AssistantPresentation(
    val name: String,
    val avatar: Avatar = Avatar.Dummy,
    val useAssistantAvatar: Boolean = false,
)

data class MessageSpeechActions(
    val isSpeaking: Boolean,
    val onSpeak: (String) -> Unit,
    val onStop: () -> Unit,
)
