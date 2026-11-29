package me.rerere.rikkahub.ui.context

import android.content.Context
import android.graphics.Bitmap
import android.net.Uri
import androidx.compose.foundation.layout.Box
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import me.rerere.ai.ui.UIMessagePart
import me.rerere.rikkahub.data.datastore.DisplaySetting
import me.rerere.ui.toast.Toaster
import me.rerere.ui.toast.ToasterState
import me.rerere.ui.toast.rememberToasterState

data class ManagedAttachment(val relativePath: String, val displayName: String)

/** A host supplies document storage and resolves paths within the current conversation. */
interface AttachmentStore {
    suspend fun importContent(uris: List<Uri>): List<Uri>
    suspend fun importBytes(bytes: ByteArray, displayName: String, mimeType: String): Uri?
    suspend fun importText(text: String): UIMessagePart.Document?
    suspend fun removeTemporary(uris: List<Uri>)
    suspend fun saveImage(context: Context, url: String)
    suspend fun saveBitmap(context: Context, bitmap: Bitmap, displayName: String)
}

internal val LocalAttachmentStore = staticCompositionLocalOf<AttachmentStore?> { null }
internal val LocalManagedAttachments = staticCompositionLocalOf<List<ManagedAttachment>> { emptyList() }
internal val LocalDisplaySettings = staticCompositionLocalOf { DisplaySetting() }
internal val LocalWorkspaceImageResolver = staticCompositionLocalOf<(suspend (String) -> String?)?> { null }
internal val LocalWebPreview = staticCompositionLocalOf<((String) -> Unit)?> { null }

@Composable
fun ComponentEnvironment(
    displaySettings: DisplaySetting = DisplaySetting(),
    attachments: AttachmentStore? = null,
    managedAttachments: List<ManagedAttachment> = emptyList(),
    resolveWorkspaceImage: (suspend (String) -> String?)? = null,
    openWebPreview: ((contentId: String) -> Unit)? = null,
    toasterState: ToasterState = rememberToasterState(),
    content: @Composable () -> Unit,
) {
    CompositionLocalProvider(
        LocalDisplaySettings provides displaySettings,
        LocalAttachmentStore provides attachments,
        LocalManagedAttachments provides managedAttachments,
        LocalWorkspaceImageResolver provides resolveWorkspaceImage,
        LocalWebPreview provides openWebPreview,
        LocalToaster provides toasterState,
    ) {
        Box {
            content()
            Toaster(state = toasterState, modifier = Modifier.align(Alignment.TopCenter))
        }
    }
}
