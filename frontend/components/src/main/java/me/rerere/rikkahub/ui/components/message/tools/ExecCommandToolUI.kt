package me.rerere.rikkahub.ui.components.message.tools

import androidx.compose.runtime.Composable

internal object ExecCommandToolUI : ToolUIRenderer {
    override val toolName = "exec_command"

    @Composable
    override fun subtitle(context: ToolUIContext): String? =
        context.arguments.getStringContent("cmd")
            ?.lineSequence()
            ?.firstOrNull { it.isNotBlank() }
            ?.trim()
}
