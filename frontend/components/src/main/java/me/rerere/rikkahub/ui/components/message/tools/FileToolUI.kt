package me.rerere.rikkahub.ui.components.message.tools

import androidx.compose.runtime.Composable

internal object ViewImageToolUI : ToolUIRenderer {
    override val toolName = "view_image"

    @Composable
    override fun subtitle(context: ToolUIContext): String? = context.arguments.getStringContent("path")
}

internal object ApplyPatchToolUI : ToolUIRenderer {
    override val toolName = "apply_patch"

    @Composable
    override fun subtitle(context: ToolUIContext): String? = context.arguments.getStringContent("patch")
        ?.lineSequence()
        ?.map(String::trim)
        ?.firstNotNullOfOrNull { line ->
            line.substringAfter(" File: ", "").takeIf { line.startsWith("*** ") && it.isNotBlank() }
        }

    @Composable
    override fun Preview(context: ToolUIContext, onDismissRequest: () -> Unit) {
        val patch = context.arguments.getStringContent("patch")
        if (patch == null) DefaultToolPreview(context)
        else DefaultToolPreview(context, argumentsCode = patch, argumentsLanguage = "diff")
    }
}
