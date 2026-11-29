// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/web/WebServerManager.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

data class WebAccessStatus(
    val isRunning: Boolean = false,
    val isLoading: Boolean = false,
    val port: Int = 8080,
    val localhostOnly: Boolean = false,
    val hostname: String? = null,
    val address: String? = null,
    val error: String? = null
)
