// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/utils/ChatUtil.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.utils

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import me.rerere.ai.ui.UIMessage

fun Context.copyMessageToClipboard(message: UIMessage) {
    writeClipboardText(message.toText())
}

fun Context.writeClipboardText(text: String) {
    getSystemService(ClipboardManager::class.java)?.setPrimaryClip(ClipData.newPlainText("message", text))
}
