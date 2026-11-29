// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/service/BackgroundShellManager.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ai

enum class BackgroundShellStatus {
    RUNNING,
    EXITED,
    KILLED,
}

data class BackgroundShellTask(
    val id: String,
    val command: String,
    /** 日志在执行环境内的路径 */
    val logPath: String,
    val startedAt: Long,
    val status: BackgroundShellStatus = BackgroundShellStatus.RUNNING,
    val exitCode: Int? = null,
    val endedAt: Long? = null,
)

/** 给用户看的日志末尾, [truncated] 表示前面还有更早的内容 */
data class BackgroundShellLogTail(
    val text: String,
    val truncated: Boolean,
)
