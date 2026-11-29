// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: workspace/src/main/java/me/rerere/workspace/Workspace.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.workspace

data class WorkspaceFileEntry(
    val path: String,
    val name: String,
    val isDirectory: Boolean,
    val sizeBytes: Long,
    val updatedAt: Long,
)
