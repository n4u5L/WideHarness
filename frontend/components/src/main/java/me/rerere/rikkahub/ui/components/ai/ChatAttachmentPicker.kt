// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/ai/ChatAttachmentPicker.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ai

import android.net.Uri
import android.provider.OpenableColumns
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalResources
import androidx.core.content.FileProvider
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import me.rerere.ai.ui.UIMessagePart
import me.rerere.rikkahub.R
import me.rerere.rikkahub.data.datastore.DisplaySetting
import me.rerere.rikkahub.ui.context.AttachmentStore
import me.rerere.rikkahub.ui.context.LocalAttachmentStore
import me.rerere.rikkahub.ui.context.LocalDisplaySettings
import me.rerere.rikkahub.ui.components.ui.permission.PermissionCamera
import me.rerere.rikkahub.ui.components.ui.permission.PermissionManager
import me.rerere.rikkahub.ui.components.ui.permission.rememberPermissionState
import me.rerere.rikkahub.ui.context.LocalToaster
import me.rerere.rikkahub.ui.hooks.ChatInputState
import me.rerere.rikkahub.utils.isAllowedFileType
import me.rerere.ui.sketch.SketchDialog
import me.rerere.ui.sketch.SketchResult
import me.rerere.ui.toast.ToastType
import java.io.File

data class ChatAttachmentPickerActions(
    val onTakePicture: () -> Unit,
    val onPickImage: () -> Unit,
    val onPickVideo: () -> Unit,
    val onPickAudio: () -> Unit,
    val onPickFile: () -> Unit,
    val onSketch: () -> Unit,
)

@Composable
fun rememberChatAttachmentPickerActions(
    inputState: ChatInputState,
    displaySettings: DisplaySetting = LocalDisplaySettings.current,
    onAttachmentAdded: () -> Unit,
): ChatAttachmentPickerActions {
    val context = LocalContext.current
    val resources = LocalResources.current
    val toaster = LocalToaster.current
    val store = requireNotNull(LocalAttachmentStore.current) { "Provide an AttachmentStore in ComponentEnvironment" }
    val scope = rememberCoroutineScope()

    suspend fun addImported(uris: List<Uri>, add: (List<Uri>) -> Unit) {
        try {
            val imported = store.importContent(uris)
            if (imported.isNotEmpty()) {
                add(imported)
                onAttachmentAdded()
            }
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            toaster.show(error.message ?: "无法导入附件", type = ToastType.Error)
        }
    }
    val cameraPermission = rememberPermissionState(PermissionCamera)
    PermissionManager(permissionState = cameraPermission)

    var cameraOutputUri by remember { mutableStateOf<Uri?>(null) }
    var cameraOutputFile by remember { mutableStateOf<File?>(null) }
    val launchCameraCrop = useCropLauncher(
        onCroppedImageReady = { croppedUri ->
            addImported(listOf(croppedUri), inputState::addImages)
        },
        onCleanup = {
            cameraOutputFile?.delete()
            cameraOutputFile = null
            cameraOutputUri = null
        }
    )
    val cameraLauncher = rememberLauncherForActivityResult(ActivityResultContracts.TakePicture()) { captureSuccessful ->
        val uri = cameraOutputUri
        if (captureSuccessful && uri != null && !displaySettings.skipCropImage) {
            launchCameraCrop(uri)
        } else {
            val output = cameraOutputFile
            cameraOutputFile = null
            cameraOutputUri = null
            scope.launch {
                try {
                    if (captureSuccessful && uri != null) addImported(listOf(uri), inputState::addImages)
                } finally {
                    output?.delete()
                }
            }
        }
    }
    val onTakePicture: () -> Unit = {
        if (cameraPermission.allRequiredPermissionsGranted && cameraOutputFile == null) {
            val directory = File(context.cacheDir, "wideharness_camera").apply { mkdirs() }
            val output = File.createTempFile("camera_", ".jpg", directory)
            val uri = FileProvider.getUriForFile(context, "${context.packageName}.wideharness.camera", output)
            cameraOutputFile = output
            cameraOutputUri = uri
            try {
                cameraLauncher.launch(uri)
            } catch (error: android.content.ActivityNotFoundException) {
                output.delete()
                cameraOutputFile = null
                cameraOutputUri = null
                toaster.show(resources.getString(R.string.wideharness_camera_unavailable), type = ToastType.Error)
            }
        } else if (!cameraPermission.allRequiredPermissionsGranted) {
            cameraPermission.requestPermissions()
        }
    }

    val launchImageCrop = useCropLauncher(
        onCroppedImageReady = { croppedUri ->
            addImported(listOf(croppedUri), inputState::addImages)
        },
    )
    val imagePickerLauncher =
        rememberLauncherForActivityResult(ActivityResultContracts.GetMultipleContents()) { selectedUris ->
            if (selectedUris.isNotEmpty()) {
                if (!displaySettings.skipCropImage && selectedUris.size == 1) {
                    launchImageCrop(selectedUris.first())
                } else {
                    scope.launch { addImported(selectedUris, inputState::addImages) }
                }
            }
        }

    val videoPickerLauncher =
        rememberLauncherForActivityResult(ActivityResultContracts.GetMultipleContents()) { selectedUris ->
            if (selectedUris.isNotEmpty()) {
                scope.launch { addImported(selectedUris, inputState::addVideos) }
            }
        }

    val audioPickerLauncher =
        rememberLauncherForActivityResult(ActivityResultContracts.GetMultipleContents()) { selectedUris ->
            if (selectedUris.isNotEmpty()) {
                scope.launch { addImported(selectedUris, inputState::addAudios) }
            }
        }

    val filePickerLauncher =
        rememberLauncherForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
            scope.launch {
                val documents = uris.mapNotNull { uri ->
                    val (fileName, mime) = withContext(Dispatchers.IO) {
                        val resolver = context.contentResolver
                        val name = resolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)
                            ?.use { if (it.moveToFirst()) it.getString(0) else null }
                            ?: uri.lastPathSegment.orEmpty().substringAfterLast('/').ifBlank { "file" }
                        name to (resolver.getType(uri) ?: "application/octet-stream")
                    }
                    if (isAllowedFileType(fileName, mime)) {
                        val localUri = store.importContent(listOf(uri)).firstOrNull()
                            ?: run {
                                toaster.show(
                                    resources.getString(R.string.chat_input_file_read_failed, fileName),
                                    type = ToastType.Error
                                )
                                return@mapNotNull null
                            }
                        UIMessagePart.Document(url = localUri.toString(), fileName = fileName, mime = mime)
                    } else {
                        toaster.show(
                            resources.getString(R.string.chat_input_unsupported_file_type, fileName),
                            type = ToastType.Error
                        )
                        null
                    }
                }
                if (documents.isNotEmpty()) {
                    inputState.addFiles(documents)
                    onAttachmentAdded()
                }
            }
        }

    var showSketch by remember { mutableStateOf(false) }
    if (showSketch) {
        SketchDialog(
            onDismiss = { showSketch = false },
            onConfirm = { result ->
                showSketch = false
                scope.launch {
                    try {
                        store.importSketch(result)?.let { uri ->
                            inputState.addImages(listOf(uri))
                            onAttachmentAdded()
                        }
                    } catch (error: CancellationException) {
                        throw error
                    } catch (error: Exception) {
                        toaster.show(error.message ?: "无法导入图片", type = ToastType.Error)
                    }
                }
            },
        )
    }

    return ChatAttachmentPickerActions(
        onTakePicture = onTakePicture,
        onPickImage = { imagePickerLauncher.launch("image/*") },
        onPickVideo = { videoPickerLauncher.launch("video/*") },
        onPickAudio = { audioPickerLauncher.launch("audio/*") },
        onPickFile = { filePickerLauncher.launch(arrayOf("*/*")) },
        onSketch = { showSketch = true },
    )
}

/** 把画板的结果存成聊天附件。 */
internal suspend fun AttachmentStore.importSketch(result: SketchResult): Uri? = withContext(Dispatchers.IO) {
    importBytes(result.encode(), "sketch.${result.extension}", result.mimeType)
}
