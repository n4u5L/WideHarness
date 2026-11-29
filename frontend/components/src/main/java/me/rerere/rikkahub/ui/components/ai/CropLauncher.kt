// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/ai/CropLauncher.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ai

import android.util.Log
import kotlinx.coroutines.CancellationException
import me.rerere.rikkahub.R
import android.graphics.Bitmap
import android.net.Uri
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.core.net.toUri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import me.rerere.rikkahub.ui.context.LocalToaster
import me.rerere.ui.crop.ImageCropDialog
import me.rerere.ui.toast.ToastType
import java.io.File

/**
 * 返回一个打开裁剪对话框的函数。裁好的图片先写成临时的 JPEG 交给 [onCroppedImageReady]，回调结束后删除；
 * 不管裁剪完成还是取消，最后都会调用 [onCleanup]。
 *
 * @param aspectRatio 固定的宽高比（宽 / 高），为空时可以自由裁剪
 */
@Composable
fun useCropLauncher(
    onCroppedImageReady: suspend (Uri) -> Unit,
    onCleanup: (() -> Unit)? = null,
    aspectRatio: Float? = null,
): (Uri) -> Unit {
    val context = LocalContext.current
    val toaster = LocalToaster.current
    val scope = rememberCoroutineScope()
    var source by remember { mutableStateOf<Uri?>(null) }
    // 写文件期间对话框还开着，防止连点确认存出两张
    var saving by remember { mutableStateOf(false) }

    fun finish() {
        source = null
        onCleanup?.invoke()
    }

    source?.let { uri ->
        ImageCropDialog(
            image = uri,
            aspectRatio = aspectRatio,
            onDismiss = { if (!saving) finish() },
            onConfirm = { bitmap ->
                if (saving) return@ImageCropDialog
                saving = true
                scope.launch {
                    var outputFile: File? = null
                    try {
                        withContext(Dispatchers.IO) {
                            val file = File.createTempFile("crop_output_", ".jpg", context.cacheDir)
                            outputFile = file
                            check(file.outputStream().use { bitmap.compress(Bitmap.CompressFormat.JPEG, 90, it) })
                        }
                        onCroppedImageReady(requireNotNull(outputFile).toUri())
                    } catch (error: CancellationException) {
                        throw error
                    } catch (error: Exception) {
                        Log.w("CropLauncher", "Image crop failed", error)
                        toaster.show(context.getString(R.string.wideharness_crop_failed), type = ToastType.Error)
                    } finally {
                        outputFile?.delete()
                        saving = false
                        finish()
                    }
                }
            },
        )
    }

    return { source = it }
}
