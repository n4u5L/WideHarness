// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/ui/TTSController.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ui

import androidx.compose.animation.AnimatedVisibility
import me.rerere.ui.toast.ToastType
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledTonalIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.ArrowLeft01
import me.rerere.hugeicons.stroke.ArrowRight01
import me.rerere.hugeicons.stroke.Cancel01
import me.rerere.hugeicons.stroke.Forward02
import me.rerere.hugeicons.stroke.Pause
import me.rerere.hugeicons.stroke.Play
import me.rerere.rikkahub.ui.context.LocalToaster
import me.rerere.tts.model.PlaybackState
import me.rerere.tts.model.PlaybackStatus

data class PlaybackActions(
    val pause: () -> Unit,
    val resume: () -> Unit,
    val stop: () -> Unit,
    val seekForward: (Long) -> Unit,
    val setSpeed: (Float) -> Unit,
)

@Composable
fun TTSController(
    playbackState: PlaybackState,
    actions: PlaybackActions,
) {
    val toaster = LocalToaster.current

    val isSpeaking = playbackState.status == PlaybackStatus.Playing ||
        playbackState.status == PlaybackStatus.Buffering ||
        playbackState.status == PlaybackStatus.Paused
    var isVisible by remember { mutableStateOf(false) }

    LaunchedEffect(playbackState.errorMessage, toaster) {
        playbackState.errorMessage?.let { toaster.show(message = it, type = ToastType.Error) }
    }

    LaunchedEffect(playbackState.status) {
        isVisible = isSpeaking
    }

    FloatingWindow(
        tag = "tts_controller",
        visibility = isVisible
    ) {
        var expand by remember { mutableStateOf(false) }
        Surface(
            shape = CircleShape,
            color = MaterialTheme.colorScheme.surface,
            tonalElevation = 4.dp,
            modifier = Modifier.padding(8.dp),
            shadowElevation = 4.dp,
        ) {
            Row(
                modifier = Modifier.padding(4.dp),
                horizontalArrangement = Arrangement.spacedBy(4.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                PlayPauseButton(playbackState = playbackState, actions = actions)

                IconButton(
                    onClick = {
                        actions.stop()
                        isVisible = false
                    }
                ) {
                    Icon(
                        imageVector = HugeIcons.Cancel01,
                        contentDescription = null,
                    )
                }

                AnimatedVisibility(expand) {
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(4.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        SpeedButton(playbackState, actions)

                        FastForwardButton(actions = actions)
                    }
                }

                IconButton(
                    onClick = {
                        expand = !expand
                    }
                ) {
                    Icon(
                        imageVector = if (expand) HugeIcons.ArrowLeft01 else HugeIcons.ArrowRight01,
                        contentDescription = null,
                    )
                }
            }
        }
    }
}

@Composable
private fun FastForwardButton(actions: PlaybackActions) {
    IconButton(
        onClick = {
            actions.seekForward(5000)
        }
    ) {
        Icon(
            imageVector = HugeIcons.Forward02,
            contentDescription = null,
        )
    }
}

@Composable
private fun PlayPauseButton(
    playbackState: PlaybackState,
    actions: PlaybackActions
) {
    FilledTonalIconButton(
        onClick = {
            when (playbackState.status) {
                PlaybackStatus.Playing -> {
                    actions.pause()
                }

                else -> {
                    actions.resume()
                }
            }
        },
        colors = IconButtonDefaults.filledTonalIconButtonColors(
            containerColor = MaterialTheme.colorScheme.tertiaryContainer,
            contentColor = MaterialTheme.colorScheme.onTertiaryContainer
        )
    ) {
        Icon(
            imageVector = if (playbackState.status == PlaybackStatus.Playing) HugeIcons.Pause else HugeIcons.Play,
            contentDescription = null,
        )
        if (playbackState.status == PlaybackStatus.Playing || playbackState.status == PlaybackStatus.Buffering || playbackState.status == PlaybackStatus.Paused) {
            CircularProgressIndicator(
                progress = {
                    if (playbackState.status == PlaybackStatus.Playing) {
                        (playbackState.positionMs.toFloat() / playbackState.durationMs.coerceAtLeast(1L)).coerceIn(0f, 1f)
                    } else {
                        0f
                    }
                },
                color = MaterialTheme.colorScheme.tertiary,
                strokeWidth = 2.dp,
                trackColor = Color.Transparent
            )
            CircularProgressIndicator(
                progress = {
                    if (playbackState.status == PlaybackStatus.Playing) {
                        (playbackState.currentChunkIndex.toFloat() / playbackState.totalChunks.coerceAtLeast(1)).coerceIn(0f, 1f)
                    } else {
                        0f
                    }
                },
                color = MaterialTheme.colorScheme.tertiary,
                modifier = Modifier.padding(2.dp),
                strokeWidth = 2.dp,
                trackColor = Color.Transparent
            )
        }
    }
}

@Composable
private fun SpeedButton(
    playbackState: PlaybackState,
    actions: PlaybackActions
) {
    TextButton(
        onClick = {
            when (playbackState.speed) {
                0.8f -> {
                    actions.setSpeed(1.0f)
                }

                1.0f -> {
                    actions.setSpeed(1.2f)
                }

                1.2f -> {
                    actions.setSpeed(1.5f)
                }

                1.5f -> {
                    actions.setSpeed(0.8f)
                }

                else -> {
                    actions.setSpeed(1.0f)
                }
            }
        }
    ) {
        Text(text = "x${"%.1f".format(playbackState.speed)}")
    }
}
