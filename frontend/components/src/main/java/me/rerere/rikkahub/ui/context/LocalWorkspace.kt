// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/context/LocalWorkspace.kt

package me.rerere.rikkahub.ui.context

import androidx.compose.runtime.compositionLocalOf

/**
 * 当前内容所属的工作区 ID, 用于把 Markdown 里引用的 Rootfs 绝对路径 (如 /workspace/out.png) 解析成宿主机文件
 */
val LocalWorkspaceId = compositionLocalOf<String?> { null }
