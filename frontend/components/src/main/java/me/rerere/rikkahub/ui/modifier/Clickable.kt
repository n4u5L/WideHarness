// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/modifier/Clickable.kt

package me.rerere.rikkahub.ui.modifier

import androidx.compose.foundation.LocalIndication
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role

@Composable
fun Modifier.onClick(
    enabled: Boolean = true,
    onClick: () -> Unit
): Modifier = this.then(Modifier.clickable(
    onClick = onClick,
    interactionSource = remember { MutableInteractionSource() },
    indication = LocalIndication.current,
    role = Role.Button,
))
