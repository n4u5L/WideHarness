// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/ui/ShareSheet.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ui

import android.content.Intent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.SheetValue
import androidx.compose.material3.rememberBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Share03
import me.rerere.rikkahub.R
import java.net.URI
import kotlin.io.encoding.Base64

@Composable
fun ShareSheet(
    state: ShareSheetState,
) {
    val context = LocalContext.current
    val payload = state.currentProvider?.let { provider -> remember(provider) { provider.encodeForShare() } }
    if (state.isShow && payload != null) {
        ModalBottomSheet(
            onDismissRequest = {
                state.dismiss()
            },
            sheetState = rememberBottomSheetState(initialValue = SheetValue.Hidden, enabledValues = setOf(SheetValue.Hidden, SheetValue.Expanded))
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(16.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Text(stringResource(R.string.wideharness_share_provider), style = MaterialTheme.typography.titleLarge)

                    IconButton(
                        onClick = {
                            val intent = Intent(Intent.ACTION_SEND)
                            intent.type = "text/plain"
                            intent.putExtra(
                                Intent.EXTRA_TEXT,
                                payload
                            )
                            try {
                                context.startActivity(Intent.createChooser(intent, null))
                            } catch (e: Exception) {
                                e.printStackTrace()
                            }
                        }
                    ) {
                        Icon(HugeIcons.Share03, stringResource(R.string.share))
                    }
                }

                QRCode(
                    value = payload,
                    modifier = Modifier
                        .clip(RoundedCornerShape(8.dp))
                        .fillMaxWidth()
                        .aspectRatio(1f)
                )
            }
        }
    }
}

@Serializable
data class SharedProvider(
    val displayName: String,
    val protocol: String,
    val baseUrl: String? = null,
) {
    init {
        require(protocol in setOf("responses", "chat_completions", "anthropic_messages", "gemini"))
        if (baseUrl != null) {
            val url = URI(baseUrl)
            require(url.scheme in setOf("https", "http") && url.host != null)
            require(url.rawUserInfo == null && url.rawQuery == null && url.rawFragment == null)
        }
    }
}

private const val SHARE_PREFIX = "wideharness-provider:v1:"

fun SharedProvider.encodeForShare(): String =
    SHARE_PREFIX + Base64.encode(Json.encodeToString(this).encodeToByteArray())

fun decodeSharedProvider(value: String): SharedProvider {
    require(value.startsWith(SHARE_PREFIX)) { "Invalid WideHarness provider configuration" }
    val json = Base64.decode(value.removePrefix(SHARE_PREFIX)).decodeToString()
    return Json.decodeFromString(json)
}

class ShareSheetState {
    private var show by mutableStateOf(false)
    val isShow get() = show

    private var provider by mutableStateOf<SharedProvider?>(null)
    val currentProvider get() = provider

    fun show(provider: SharedProvider) {
        this.show = true
        this.provider = provider
    }

    fun dismiss() {
        this.show = false
        this.provider = null
    }
}

@Composable
fun rememberShareSheetState(): ShareSheetState {
    return remember { ShareSheetState() }
}
