package com.wideharness.frontend

import android.content.ContentValues
import android.content.Context
import android.graphics.Bitmap
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import androidx.core.net.toUri
import java.io.File
import java.io.IOException
import java.io.InputStream
import kotlin.uuid.Uuid
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import me.rerere.ai.ui.UIMessagePart
import me.rerere.rikkahub.ui.context.AttachmentStore

internal class ChatAttachments(private val context: Context) : AttachmentStore {
    private val directory = File(context.noBackupFilesDir, "chat-images")

    override suspend fun importContent(uris: List<Uri>): List<Uri> = withContext(Dispatchers.IO) {
        val imported = mutableListOf<File>()
        try {
            for (uri in uris) {
                val file = newFile()
                imported.add(file)
                open(uri).use { input ->
                    file.outputStream().use { output ->
                        val buffer = ByteArray(DEFAULT_BUFFER_SIZE)
                        var size = 0
                        while (true) {
                            val count = input.read(buffer)
                            if (count == -1) break
                            size += count
                            require(size <= MAX_IMAGE_BYTES) { "单张图片不能超过 20 MiB" }
                            output.write(buffer, 0, count)
                        }
                    }
                }
            }
            imported.map { it.toUri() }
        } catch (error: Exception) {
            imported.forEach { it.delete() }
            throw error
        }
    }

    override suspend fun importBytes(bytes: ByteArray, displayName: String, mimeType: String): Uri? =
        withContext(Dispatchers.IO) {
            if (!mimeType.startsWith("image/")) return@withContext null
            require(bytes.size <= MAX_IMAGE_BYTES) { "单张图片不能超过 20 MiB" }
            val file = newFile()
            try {
                file.writeBytes(bytes)
                file.toUri()
            } catch (error: Exception) {
                file.delete()
                throw error
            }
        }

    override suspend fun importText(text: String): UIMessagePart.Document? = null

    override suspend fun removeTemporary(uris: List<Uri>) {
        withContext(Dispatchers.IO) {
            uris.forEach { uri ->
                val file = uri.path?.let(::File)
                if (uri.scheme == "file" && file?.parentFile == directory) file.delete()
            }
        }
    }

    override suspend fun saveImage(context: Context, url: String) {
        withContext(Dispatchers.IO) {
            val source = if (url.startsWith("data:image/") && ";base64," in url) {
                Base64.decode(url.substringAfter(";base64,"), Base64.DEFAULT).inputStream()
            } else open(url.toUri())
            val bitmap = source.use { android.graphics.BitmapFactory.decodeStream(it) }
                ?: throw IOException("无法读取图片")
            try {
                saveBitmap(context, bitmap, "WideHarness-${System.currentTimeMillis()}.png")
            } finally {
                bitmap.recycle()
            }
        }
    }

    override suspend fun saveBitmap(context: Context, bitmap: Bitmap, displayName: String) {
        withContext(Dispatchers.IO) {
            val values = ContentValues().apply {
                put(MediaStore.Images.Media.DISPLAY_NAME, displayName)
                put(MediaStore.Images.Media.MIME_TYPE, "image/png")
                if (Build.VERSION.SDK_INT >= 29) {
                    put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES)
                    put(MediaStore.Images.Media.IS_PENDING, 1)
                }
            }
            val resolver = context.contentResolver
            val uri = resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values)
                ?: throw IOException("无法保存图片")
            try {
                val output = resolver.openOutputStream(uri) ?: throw IOException("无法保存图片")
                output.use { stream -> check(bitmap.compress(Bitmap.CompressFormat.PNG, 100, stream)) }
                if (Build.VERSION.SDK_INT >= 29) {
                    values.clear()
                    values.put(MediaStore.Images.Media.IS_PENDING, 0)
                    resolver.update(uri, values, null, null)
                }
            } catch (error: Exception) {
                resolver.delete(uri, null, null)
                throw error
            }
        }
    }

    private fun newFile(): File {
        check(directory.isDirectory || directory.mkdirs()) { "无法创建图片目录" }
        return File(directory, Uuid.random().toString())
    }

    private fun open(uri: Uri): InputStream =
        context.contentResolver.openInputStream(uri) ?: throw IOException("无法读取图片")

    private companion object {
        const val MAX_IMAGE_BYTES = 20 * 1024 * 1024
    }
}
