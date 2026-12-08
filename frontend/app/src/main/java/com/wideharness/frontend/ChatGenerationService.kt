package com.wideharness.frontend

import android.app.Application
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import java.io.IOException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.withTimeoutOrNull

private const val CHANNEL_ID = "wideharness_chat_generation"
private const val NOTIFICATION_ID = 1340
private const val START_REQUEST = "chat_generation_start_request"
private const val LOG_TAG = "ChatGenerationService"

class ChatGenerationService : Service() {
    private val generation get() = FrontendRuntime.get(application).generation

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val request = intent?.getIntExtra(START_REQUEST, 0) ?: 0
        try {
            val notification = buildNotification()
            if (Build.VERSION.SDK_INT >= 29) {
                val type = ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
                startForeground(NOTIFICATION_ID, notification, type)
                check(foregroundServiceType and type != 0) { "Chat service did not enter foreground" }
            } else {
                startForeground(NOTIFICATION_ID, notification)
            }
        } catch (error: RuntimeException) {
            generation.startFailed(request, error)
            stopSelfResult(startId)
            return START_NOT_STICKY
        }
        generation.started(this, startId, request)
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        generation.destroyed(this)
        super.onDestroy()
    }

    private fun buildNotification(): Notification {
        getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "聊天生成", NotificationManager.IMPORTANCE_LOW),
        )
        return Notification.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("正在生成聊天回复")
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setShowWhen(false)
            .setCategory(Notification.CATEGORY_PROGRESS)
            .apply {
                if (Build.VERSION.SDK_INT >= 31) setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
            }
            .build()
    }
}

// Accessed by the application scope and Service callbacks on the main thread.
internal class ChatGeneration(private val application: Application) {
    private class StartRequest(val id: Int, val ready: CompletableDeferred<Boolean> = CompletableDeferred())
    private data class Foreground(val service: ChatGenerationService, val startId: Int)

    private val work = mutableSetOf<String>()
    private var nextRequestId = 0
    private var starting: StartRequest? = null
    private var foreground: Foreground? = null

    fun retain(id: String) {
        check(work.add(id))
    }

    suspend fun awaitForeground() {
        if (foreground != null) return
        val request = starting ?: StartRequest(++nextRequestId).also { start ->
            starting = start
            try {
                val intent = Intent(application, ChatGenerationService::class.java).putExtra(START_REQUEST, start.id)
                checkNotNull(application.startForegroundService(intent))
            } catch (error: RuntimeException) {
                startFailed(start.id, error)
            }
        }
        if (withTimeoutOrNull(10_000) { request.ready.await() } != true) {
            if (starting === request) startFailed(request.id, IOException("等待聊天服务进入前台超时"))
            throw IOException("无法启动聊天前台服务，请重试发送")
        }
    }

    fun release(id: String) {
        work.remove(id)
        if (work.isEmpty()) foreground?.let(::stop)
    }

    fun started(service: ChatGenerationService, startId: Int, requestId: Int) {
        val running = Foreground(service, startId)
        val request = starting?.takeIf { it.id == requestId }
        if (work.isEmpty() || (request == null && foreground?.service !== service)) {
            stop(running)
            return
        }
        foreground = running
        if (request != null) {
            starting = null
            request.ready.complete(true)
        }
    }

    fun startFailed(requestId: Int, error: Exception) {
        Log.w(LOG_TAG, "Unable to start chat foreground service", error)
        val request = starting?.takeIf { it.id == requestId } ?: return
        starting = null
        request.ready.complete(false)
    }

    fun destroyed(service: ChatGenerationService) {
        if (foreground?.service === service) foreground = null
    }

    private fun stop(running: Foreground) {
        if (running.service.stopSelfResult(running.startId)) {
            if (foreground?.service === running.service) foreground = null
        }
    }
}
