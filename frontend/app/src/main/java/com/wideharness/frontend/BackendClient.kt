package com.wideharness.frontend

import android.util.Log
import dev.wideharness.frontend.backend.TermuxTurnEvent
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.EOFException
import java.io.IOException
import kotlin.uuid.Uuid
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonObjectBuilder
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.put
import me.rerere.ai.core.ReasoningLevel
import me.rerere.ai.provider.Modality
import me.rerere.ai.provider.ModelCapabilities
import me.rerere.ai.provider.ModelKey
import me.rerere.ai.ui.UIMessage

private const val MAX_FRAME = 16 * 1024 * 1024
private const val BACKEND_HANDSHAKE_TIMEOUT_MS = 60_000L
private const val STARTUP_INDEX_IDLE_TIMEOUT_MS = 30_000L
private const val TURN_INPUT_REPLY_TIMEOUT_MS = 30_000L

class BackendStartupException(message: String, val canReinstallDependencies: Boolean, cause: Throwable) :
    IOException(message, cause)

internal data class BackendIndex(val workspaces: List<Workspace>, val conversations: List<JsonObject>)

internal data class BackendModelConfig(
    val connectionId: String,
    val protocol: String,
    val apiKey: String,
    val baseUrl: String,
    val modelId: String,
    val modelDisplayName: String = modelId,
    val reasoningLevel: ReasoningLevel? = null,
    val inputModalities: List<Modality> = listOf(Modality.TEXT),
    val contextWindowTokens: Int? = null,
    val maxInputTokens: Int? = null,
    val maxOutputTokens: Int? = null,
    val capabilities: ModelCapabilities = ModelCapabilities(),
    val headers: Map<String, String> = emptyMap(),
) {
    val modelKey get() = ModelKey(connectionId, modelId)
}

internal class BackendRequestRejected(message: String) : IllegalStateException(message)

internal class BackendClient(private val startWorker: (Boolean) -> Process, private val scope: CoroutineScope) {
    fun interface TurnInput {
        suspend fun queue(message: UIMessage): Boolean
    }
    private val connectLock = Mutex()
    private val lifecycleLock = Any()
    private var worker: PipeWorker? = null
    private var closed = false

    suspend fun prepare(reinstallDependencies: Boolean): BackendIndex {
        val connection = connect(reinstallDependencies)
        val workspaces = readStartupIndex(connection, "list_workspaces", "工作区索引").map { row ->
            Workspace(requireNotNull(row.string("id")), requireNotNull(row.string("name")))
        }
        val conversations = readStartupIndex(connection, "list_conversations", "会话索引")
        return BackendIndex(workspaces, conversations)
    }

    private suspend fun readStartupIndex(connection: PipeWorker, operation: String, label: String): List<JsonObject> {
        val id = Uuid.random().toString()
        val rows = mutableListOf<JsonObject>()
        try {
            connection.request(id, buildJsonObject {
                put("id", id)
                put("operation", operation)
            }, replyIdleTimeoutMillis = STARTUP_INDEX_IDLE_TIMEOUT_MS) { rows.add(it) }
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            val failure = IOException("无法读取${label}：${error.message ?: "后端请求失败"}", error)
            connection.close(failure)
            throw failure
        }
        return rows
    }

    suspend fun streamTurn(
        config: BackendModelConfig,
        conversation: Conversation,
        turnId: String,
        message: UIMessage,
        onSubmitted: (TurnInput) -> Unit,
        onEvent: (TermuxTurnEvent) -> Unit,
    ): Boolean {
        val connection = connect()
        val events = connection.subscribe(turnId)
        try {
            var settled: TermuxTurnEvent? = null
            connection.request(turnId, buildJsonObject {
                put("id", turnId)
                put("operation", "submit_turn")
                put("thread_id", conversation.id)
                put("turn_id", turnId)
                put("connection_id", config.connectionId)
                put("protocol", config.protocol)
                if (config.apiKey.isNotEmpty()) put("api_key", config.apiKey)
                if (config.baseUrl.isNotEmpty()) put("base_url", config.baseUrl)
                put("model_id", config.modelId)
                put("model_display_name", config.modelDisplayName)
                conversation.selectedModelId?.let { put("chat_model_selection", it.toWireSelection()) }
                config.reasoningLevel?.let { put("reasoning_level", it.effort) }
                put("input_modalities", JsonArray(config.inputModalities.map { JsonPrimitive(it.name.lowercase()) }))
                config.contextWindowTokens?.let { put("context_window_tokens", it) }
                config.maxInputTokens?.let { put("max_input_tokens", it) }
                config.maxOutputTokens?.let { put("max_output_tokens", it) }
                put("model_capabilities", Json.encodeToJsonElement(ModelCapabilities.serializer(), config.capabilities))
                if (config.headers.isNotEmpty()) put("headers", JsonObject(config.headers.mapValues { JsonPrimitive(it.value) }))
                put("title", conversation.title)
                conversation.reasoningLevel?.let { put("chat_reasoning_level", it.name) }
                conversation.workspaceId?.let { put("workspace_id", it) }
                put("message", Json.encodeToJsonElement(UIMessage.serializer(), message))
                put("text", message.toText().trim())
            }, replyIdleTimeoutMillis = TURN_INPUT_REPLY_TIMEOUT_MS, singleRow = true) { receipt ->
                if (receipt.string("event") != null) {
                    settled = TermuxTurnEvent.decode(receipt.toString())
                }
            }
            onSubmitted { input -> queueTurnInput(connection, conversation.id, turnId, input) }
            settled?.let { terminal ->
                onEvent(terminal)
                return true
            }
            var terminalSeen = false
            for (event in events) {
                if (event.threadId != conversation.id) continue
                if (event is TermuxTurnEvent.CleanupFinished) return !terminalSeen
                onEvent(event)
                when (event) {
                    is TermuxTurnEvent.Completed, is TermuxTurnEvent.Cancelled, is TermuxTurnEvent.Failed,
                    is TermuxTurnEvent.SettlementUnknown -> terminalSeen = true
                    else -> Unit
                }
            }
            return true
        } finally {
            connection.unsubscribe(turnId)
        }
    }

    suspend fun saveWorkspace(workspace: Workspace) {
        conversationRequest("save_workspace", null, fields = {
            put("workspace_id", workspace.id)
            put("name", workspace.name)
        })
    }

    suspend fun deleteWorkspace(id: String) {
        conversationRequest("delete_workspace", null, fields = { put("workspace_id", id) })
    }

    suspend fun moveConversation(threadId: String, workspaceId: String?) {
        conversationRequest("move_conversation", threadId, fields = {
            workspaceId?.let { put("workspace_id", it) }
        })
    }

    suspend fun readConversation(threadId: String): List<JsonObject> = buildListFrom("read_conversation", threadId)

    suspend fun turnOutcome(threadId: String, turnId: String): TermuxTurnEvent? {
        var outcome: TermuxTurnEvent? = null
        conversationRequest("turn_status", threadId, fields = { put("turn_id", turnId) }) { row ->
            if (row.string("event") != null) outcome = TermuxTurnEvent.decode(row.toString())
        }
        return outcome
    }

    suspend fun inputDelivery(threadId: String, turnId: String, messageId: String): String? {
        var delivery: String? = null
        conversationRequest("turn_status", threadId, fields = {
            put("turn_id", turnId)
            put("message_id", messageId)
        }, replyIdleTimeoutMillis = TURN_INPUT_REPLY_TIMEOUT_MS) { delivery = it.string("input_delivery") }
        return delivery
    }

    suspend fun findMessages(query: String?): List<JsonObject> {
        val rows = mutableListOf<JsonObject>()
        conversationRequest("find_messages", null, fields = { query?.let { put("query", it) } }, onRow = { rows.add(it) })
        return rows
    }

    suspend fun saveMessage(conversation: Conversation, message: UIMessage) {
        conversationRequest("save_message", conversation.id, fields = {
            put("title", conversation.title)
            conversation.workspaceId?.let { put("workspace_id", it) }
            put("message", Json.encodeToJsonElement(UIMessage.serializer(), message))
            put("text", message.toText().trim())
        })
    }

    suspend fun updateConversation(conversation: Conversation, modelSelection: ModelKey? = null) {
        conversationRequest("update_conversation", conversation.id, fields = {
            put("title", conversation.title)
            put("pinned", conversation.pinned)
            conversation.reasoningLevel?.let { put("reasoning_level", it.name) }
            modelSelection?.let { put("model_selection", it.toWireSelection()) }
        })
    }

    suspend fun setFavorite(threadId: String, messageId: String, favorite: Boolean) {
        conversationRequest("set_favorite", threadId, fields = {
            put("message_id", messageId)
            put("favorite", favorite)
        })
    }

    suspend fun deleteMessage(threadId: String, messageId: String) {
        conversationRequest("delete_message", threadId, fields = { put("message_id", messageId) })
    }

    suspend fun deleteConversation(threadId: String) = conversationRequest("delete_conversation", threadId)

    suspend fun forkConversation(threadId: String, forkId: String, messageId: String) {
        conversationRequest("fork_conversation", threadId, fields = {
            put("fork_id", forkId)
            put("message_id", messageId)
        })
    }

    private suspend fun buildListFrom(operation: String, threadId: String? = null): List<JsonObject> {
        val rows = mutableListOf<JsonObject>()
        conversationRequest(operation, threadId, onRow = { rows.add(it) })
        return rows
    }

    private suspend fun conversationRequest(
        operation: String,
        threadId: String?,
        fields: JsonObjectBuilder.() -> Unit = {},
        replyIdleTimeoutMillis: Long? = null,
        onRow: (JsonObject) -> Unit = {},
    ) {
        val requestId = Uuid.random().toString()
        connect().request(requestId, buildJsonObject {
            put("id", requestId)
            put("operation", operation)
            threadId?.let { put("thread_id", it) }
            fields()
        }, replyIdleTimeoutMillis = replyIdleTimeoutMillis, onRow = onRow)
    }

    suspend fun cancelTurn(threadId: String, turnId: String) {
        val connection = synchronized(lifecycleLock) { worker } ?: return
        if (!connection.hasTurn(turnId)) return
        val requestId = Uuid.random().toString()
        connection.request(requestId, buildJsonObject {
            put("id", requestId)
            put("operation", "cancel_turn")
            put("thread_id", threadId)
            put("turn_id", turnId)
        })
    }

    private suspend fun queueTurnInput(connection: PipeWorker, threadId: String, turnId: String, message: UIMessage): Boolean {
        val requestId = Uuid.random().toString()
        var queued: Boolean? = null
        connection.request(requestId, buildJsonObject {
            put("id", requestId)
            put("operation", "queue_turn_input")
            put("thread_id", threadId)
            put("turn_id", turnId)
            put("text", message.toText().trim())
            put("message", Json.encodeToJsonElement(UIMessage.serializer(), message))
        }, replyIdleTimeoutMillis = TURN_INPUT_REPLY_TIMEOUT_MS, singleRow = true, onRow = {
            queued = it.string("queued")?.toBooleanStrictOrNull()
        })
        return queued ?: throw IOException("追加输入是否受理尚未确认")
    }

    fun close() {
        val connection = synchronized(lifecycleLock) {
            closed = true
            worker.also { worker = null }
        }
        connection?.close(IOException("Termux 后端连接已关闭"))
    }

    private suspend fun connect(reinstallDependencies: Boolean = false): PipeWorker = connectLock.withLock {
        val existing = synchronized(lifecycleLock) {
            check(!closed)
            worker
        }
        if (reinstallDependencies) existing?.close(IOException("正在重新安装后端依赖"))
        val connection = existing?.takeUnless { it.isClosed } ?: withContext(Dispatchers.IO) {
            synchronized(lifecycleLock) { check(!closed) }
            val connection = PipeWorker(startWorker(reinstallDependencies))
            synchronized(lifecycleLock) {
                if (closed) {
                    connection.close(IOException("Termux 后端连接已关闭"))
                    error("Termux 后端连接已关闭")
                }
                worker = connection
            }
            scope.launch(Dispatchers.IO) { connection.readEvents() }
            connection
        }
        if (withTimeoutOrNull(BACKEND_HANDSHAKE_TIMEOUT_MS) { connection.awaitReady(); true } == null) {
            val error = IOException("等待 Termux 后端握手超时")
            connection.close(error)
            throw error
        }
        connection
    }

}

private class PipeWorker(private val process: Process) {
    private val input = DataInputStream(process.inputStream)
    private val output = DataOutputStream(process.outputStream)
    private val lock = Any()
    private val writeLock = Any()
    private val ready = CompletableDeferred<Unit>()
    private val replies = mutableMapOf<String, Channel<JsonObject>>()
    private val turns = mutableMapOf<String, Channel<TermuxTurnEvent>>()
    private var failure: Throwable? = null
    val isClosed: Boolean get() = synchronized(lock) { failure != null }

    suspend fun awaitReady() = ready.await()

    fun subscribe(turnId: String): Channel<TermuxTurnEvent> = synchronized(lock) {
        failure?.let { throw it }
        Channel<TermuxTurnEvent>(Channel.UNLIMITED).also { turns[turnId] = it }
    }

    fun hasTurn(turnId: String): Boolean = synchronized(lock) { turnId in turns }

    fun unsubscribe(turnId: String) {
        synchronized(lock) { turns.remove(turnId) }?.cancel()
    }

    suspend fun request(
        requestId: String,
        command: JsonObject,
        replyIdleTimeoutMillis: Long? = null,
        singleRow: Boolean = false,
        onRow: (JsonObject) -> Unit = {},
    ) {
        val payload = command.toString().toByteArray(Charsets.UTF_8)
        require(payload.size <= MAX_FRAME) { "消息超过 Termux 后端的大小限制" }
        val reply = Channel<JsonObject>(Channel.UNLIMITED)
        synchronized(lock) {
            failure?.let { throw it }
            replies[requestId] = reply
        }
        try {
            withContext(Dispatchers.IO) {
                synchronized(writeLock) {
                    output.writeInt(payload.size)
                    output.write(payload)
                    output.flush()
                }
            }
            val batches = reply.iterator()
            while (if (replyIdleTimeoutMillis == null) {
                batches.hasNext()
            } else {
                withTimeoutOrNull(replyIdleTimeoutMillis) { batches.hasNext() }
                    ?: throw IllegalStateException("等待后端回复超时")
            }) {
                val rows = batches.next()["rows"] as JsonArray
                rows.forEach { onRow(it.jsonObject) }
                if (singleRow && rows.isNotEmpty()) return
            }
        } catch (error: IOException) {
            close(error)
            throw error
        } finally {
            synchronized(lock) { replies.remove(requestId) }
            reply.cancel()
        }
    }

    fun readEvents() {
        try {
            while (true) {
                val size = input.readInt()
                if (size !in 1..MAX_FRAME) throw IOException("Termux 后端返回了无效消息")
                val bytes = ByteArray(size)
                input.readFully(bytes)
                val payload = bytes.toString(Charsets.UTF_8)
                val message = Json.parseToJsonElement(payload).jsonObject
                message.string("fatal")?.let { error(it) }
                if (message.string("ready") == "true") {
                    ready.complete(Unit)
                    continue
                }
                val requestId = message.string("reply_to")
                if (requestId != null) {
                    val reply = synchronized(lock) { replies[requestId] } ?: continue
                    val detail = message.string("error")
                    when {
                        detail != null -> reply.close(BackendRequestRejected(detail))
                        "rows" in message -> reply.trySend(message)
                        else -> reply.close()
                    }
                } else {
                    val event = TermuxTurnEvent.decode(payload)
                    synchronized(lock) { turns[event.turnId] }?.trySend(event)
                }
            }
        } catch (error: EOFException) {
            close(IOException("Termux 后端进程已退出", error))
        } catch (error: Exception) {
            Log.w("BackendClient", "Unable to read the worker pipe (${error.javaClass.simpleName})")
            close(error)
        }
    }

    fun close(error: Throwable) {
        val (pending, subscribers) = synchronized(lock) {
            if (failure != null) return
            failure = error
            (replies.values.toList() to turns.values.toList()).also {
                replies.clear()
                turns.clear()
            }
        }
        ready.completeExceptionally(error)
        pending.forEach { it.close(error) }
        subscribers.forEach { it.close(error) }
        process.destroyForcibly()
    }
}

internal fun JsonObject.string(key: String): String? = (get(key) as? JsonPrimitive)?.contentOrNull

private fun ModelKey.toWireSelection(): JsonObject = buildJsonObject {
    put("connection_id", connectionId)
    put("model_id", modelId)
}

internal fun JsonObject.modelKey(field: String): ModelKey? {
    val selection = get(field) as? JsonObject ?: return null
    val connectionId = selection.string("connection_id")?.takeIf { it.isNotBlank() } ?: return null
    val modelId = selection.string("model_id")?.takeIf { it.isNotBlank() } ?: return null
    return ModelKey(connectionId, modelId)
}

