// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/ui/ImagePreviewDialog.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.ui

import kotlinx.coroutines.CancellationException
import me.rerere.rikkahub.ui.context.LocalAttachmentStore
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalResources
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.zIndex
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.lifecycleScope
import coil3.compose.rememberAsyncImagePainter
import me.rerere.ui.toast.ToastType
import com.jvziyaoyao.scale.image.pager.ImagePager
import com.jvziyaoyao.scale.zoomable.pager.rememberZoomablePagerState
import kotlinx.coroutines.launch
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Download01
import me.rerere.rikkahub.R
import me.rerere.rikkahub.ui.context.LocalToaster

@Composable
fun ImagePreviewDialog(
    images: List<String>,
    initialPage: Int = 0,
    // 底部操作栏里额外的按钮，参数是当前页
    actions: @Composable RowScope.(page: Int) -> Unit = {},
    onDismissRequest: () -> Unit,
) {
    if (images.isEmpty()) return
    val context = LocalContext.current
    val resources = LocalResources.current
    val store = LocalAttachmentStore.current
    val state = rememberZoomablePagerState(initialPage = initialPage.coerceIn(images.indices)) { images.size }
    val toaster = LocalToaster.current
    val lifecycleOwner = LocalLifecycleOwner.current
    Dialog(
        onDismissRequest = onDismissRequest,
        properties = DialogProperties(
            dismissOnClickOutside = false,
            usePlatformDefaultWidth = false
        )
    ) {
        Box {
            ImagePager(
                modifier = Modifier.fillMaxSize(),
                pagerState = state,
                imageLoader = { index ->
                    val painter = rememberAsyncImagePainter(images[index])
                    return@ImagePager Pair(painter, painter.intrinsicSize)
                },
            )

            Row(
                modifier = Modifier
                    .align(Alignment.BottomCenter)
                    .zIndex(1f)
                    .padding(8.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                if (store != null) IconButton(
                    onClick = {
                        lifecycleOwner.lifecycleScope.launch {
                            // 保存完成前一直显示，结束后收起，避免和结果提示叠在一起
                            val saving = toaster.showProgress(resources.getString(R.string.image_preview_saving))
                            try {
                                val imgUrl = images.getOrNull(state.currentPage) ?: return@launch
                                store.saveImage(context, imgUrl)
                                toaster.show(message = resources.getString(R.string.image_preview_saved), type = ToastType.Success)
                            } catch (error: CancellationException) {
                                throw error
                            } catch (error: Exception) {
                                toaster.show(message = error.toString(), type = ToastType.Error)
                            } finally {
                                saving.dismiss()
                            }
                        }
                    }
                ) {
                    Icon(HugeIcons.Download01, null, tint = Color.White)
                }
                actions(state.currentPage)
            }
        }
    }
}
