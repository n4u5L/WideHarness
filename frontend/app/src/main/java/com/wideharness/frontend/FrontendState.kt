package com.wideharness.frontend

import android.content.SharedPreferences
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import dev.wideharness.frontend.backend.TermuxTurnEvent
import java.io.IOException
import kotlin.uuid.Uuid
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.datetime.LocalDateTime
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonPrimitive
import me.rerere.ai.core.GenerationStats
import me.rerere.ai.core.ReasoningLevel
import me.rerere.ai.provider.ModelAbility
import me.rerere.ai.provider.ModelKey
import me.rerere.ai.ui.UIMessagePart
import me.rerere.ai.provider.ModelProvider
import me.rerere.ai.provider.ProviderSetting
import me.rerere.ai.provider.modelApiKey
import me.rerere.ai.provider.modelMetadataScope
import me.rerere.ai.ui.UIMessage
import me.rerere.ai.ui.ModelSnapshot
import me.rerere.rikkahub.data.datastore.DisplaySetting
import me.rerere.rikkahub.data.model.QuickMessage
import me.rerere.rikkahub.ui.components.ai.AssistantPickerItem
import me.rerere.rikkahub.ui.hooks.ChatInputState
import me.rerere.rikkahub.ui.settings.DefaultModels
import me.rerere.rikkahub.ui.settings.PromptPreferences
import me.rerere.rikkahub.ui.settings.ThemePickerState
import me.rerere.rikkahub.ui.theme.ColorMode

internal data class Conversation(
    val id: String = Uuid.random().toString(),
    val title: String = "",
    val messages: List<UIMessage> = emptyList(),
    val pinned: Boolean = false,
    val reasoningLevel: ReasoningLevel? = null,
    val favoriteMessageIds: Set<String> = emptySet(),
    val preview: String? = null,
    val workspaceId: String? = null,
    val selectedModelId: ModelKey? = null,
)

internal data class Workspace(val id: String, val name: String)

internal class ChatUiState {
    val input = ChatInputState()
    val list = LazyListState()
    var followBottom by mutableStateOf(true)
    var hasScrollPosition = false
    var draftWorkspaceId by mutableStateOf<String?>(null)
    var draftModelId by mutableStateOf<ModelKey?>(null)
}

internal enum class UserMessageDelivery {
    Submitting, Queued, Unconfirmed, Rejected,
}

internal data class OutgoingUserMessage(
    val message: UIMessage,
    val appended: Boolean,
    val delivery: UserMessageDelivery = UserMessageDelivery.Submitting,
)

internal class FrontendState(
    private val scope: CoroutineScope,
    private val backendClient: BackendClient,
    private val generation: ChatGeneration,
    private val settingsStore: FrontendSettingsStore,
    private val themePreferences: SharedPreferences,
) {
    private class BackendTurn(val id: String, val config: BackendModelConfig) {
        val submitted = CompletableDeferred<BackendClient.TurnInput?>()
        val finished = CompletableDeferred<Unit>()
        val responseRevisions = mutableSetOf<Long>()
        var deleted = false
        var admitted = false
        var needsRecovery = false
        var needsOutcomeCheck = false
        var assistant = AssistantDraft(id)
            private set

        fun assistant(id: String?): AssistantDraft {
            if (id != null && assistant.id != id) assistant = AssistantDraft(id)
            return assistant
        }
    }

    private data class PendingInput(
        val conversationId: String,
        val turnId: String,
        val config: BackendModelConfig,
        val outgoing: OutgoingUserMessage,
    )

    private class AssistantDraft(val id: String) {
        private data class TextDraft(val index: Int, val start: Int)

        private val parts = mutableListOf<UIMessagePart?>()
        private val drafts = mutableMapOf<String, TextDraft>()
        private var lastTextId: String? = null
        var stats: GenerationStats? = null

        fun visibleParts(): List<UIMessagePart> = parts.filterNotNull()

        fun appendTextDelta(messageId: String, text: String) {
            if (text.isEmpty()) return
            val draft = drafts.getOrPut(messageId) {
                val index = textIndex(messageId)
                TextDraft(index, textAt(index).length)
            }
            setText(draft.index, messageId, textAt(draft.index) + text)
        }

        fun finishText(messageId: String?, text: String) {
            val draft = messageId?.let(drafts::remove)
            if (text.isEmpty() && draft == null) return
            val index = draft?.index ?: textIndex(messageId)
            val previous = textAt(index)
            setText(index, messageId, previous.take(draft?.start ?: previous.length) + text)
        }

        fun resetText(messageId: String) {
            val draft = drafts.remove(messageId) ?: return
            setText(draft.index, messageId, textAt(draft.index).take(draft.start))
        }

        fun clearDrafts() = drafts.keys.toList().forEach(::resetText)

        private fun textIndex(messageId: String?): Int =
            if (messageId != null && lastTextId == messageId && parts.lastOrNull() is UIMessagePart.Text) {
                parts.lastIndex
            } else {
                parts.size
            }

        private fun textAt(index: Int): String = (parts.getOrNull(index) as? UIMessagePart.Text)?.text.orEmpty()

        private fun setText(index: Int, messageId: String?, text: String) {
            // Keep an empty slot so other streams' draft indexes stay valid after a reset.
            val part = text.takeIf(String::isNotEmpty)?.let { UIMessagePart.Text(it) }
            if (index == parts.size) parts.add(part) else parts[index] = part
            if (index == parts.lastIndex) lastTextId = messageId
        }

        fun addTool(event: TermuxTurnEvent.ToolCall) {
            val toolId = "$id/${event.displayId}"
            if (parts.none { it is UIMessagePart.Tool && it.toolCallId == toolId }) {
                parts.add(event.content().copy(toolCallId = toolId))
            }
        }

        fun finishTool(event: TermuxTurnEvent.ToolOutput) {
            val toolId = "$id/${event.displayId}"
            val index = parts.indexOfFirst { it is UIMessagePart.Tool && it.toolCallId == toolId }
            val tool = parts.getOrNull(index) as? UIMessagePart.Tool ?: return
            parts[index] = tool.copy(output = event.content().output)
        }
    }

    val conversations = mutableStateListOf<Conversation>()
    val workspaces = mutableStateListOf<Workspace>()
    private val chatUiStates = mutableStateMapOf<String, ChatUiState>()
    private val loadedMessages = mutableStateMapOf<String, Boolean>()
    private val conversationLock = Mutex()
    private val pendingInputLock = Mutex()
    private val pendingInputs = mutableStateMapOf<String, PendingInput>()
    private val activeTurns = mutableStateMapOf<String, BackendTurn>()
    private val preparingTurns = mutableStateMapOf<String, Boolean>()
    private val failedForegroundInputs = mutableStateMapOf<String, UIMessage>()
    private val unconfirmedTurns = mutableStateMapOf<String, String>()
    private val fileEdits = mutableStateMapOf<String, String>()
    val backendErrors = mutableStateMapOf<String, String>()
    var workspaceError by mutableStateOf<String?>(null)
        private set
    private var settings by mutableStateOf(settingsStore.settingsFlow.value ?: FrontendSettings())
    val display get() = settings.display
    var colorMode by mutableStateOf(readColorMode())
        private set
    val theme get() = settings.theme
    val providers get() = settings.providers
    val models get() = settings.models
    val prompts get() = settings.prompts
    val autoCompress get() = settings.autoCompress
    val compressThreshold get() = settings.compressThreshold
    val playbackSpeed get() = settings.playbackSpeed
    var amoled by mutableStateOf(themePreferences.getBoolean(AMOLED_KEY, false))
        private set
    val assistants get() = settings.assistants
    var backendConnected by mutableStateOf(false)
        private set

    init {
        scope.launch {
            settingsStore.settingsFlow.filterNotNull().collect { settings = it }
        }
        scope.launch(start = CoroutineStart.UNDISPATCHED) {
            val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
                when (key) {
                    COLOR_MODE_KEY -> colorMode = readColorMode()
                    AMOLED_KEY -> amoled = themePreferences.getBoolean(AMOLED_KEY, false)
                    else -> Unit
                }
            }
            themePreferences.registerOnSharedPreferenceChangeListener(listener)
            try {
                awaitCancellation()
            } finally {
                themePreferences.unregisterOnSharedPreferenceChangeListener(listener)
            }
        }
    }

    fun chatUiState(id: String): ChatUiState = chatUiStates.getOrPut(id, ::ChatUiState)

    fun conversation(id: String): Conversation =
        conversations.firstOrNull { it.id == id }
            ?: Conversation(
                id = id,
                workspaceId = chatUiStates[id]?.draftWorkspaceId?.takeIf { workspaceId -> workspaces.any { it.id == workspaceId } },
                selectedModelId = chatUiStates[id]?.draftModelId,
            )

    val draftConversations: List<Conversation>
        get() {
            val savedIds = conversations.mapTo(hashSetOf()) { it.id }
            val pending = pendingInputs.values.associate { it.conversationId to it.outgoing.message }
            return chatUiStates.mapNotNull { (id, chat) ->
                if (id in savedIds) return@mapNotNull null
                val unsent = failedForegroundInputs[id] ?: pending[id]
                if (chat.input.isEmpty() && unsent == null && !isBackendTurnActive(id)) return@mapNotNull null
                val title = chat.input.textContent.text.toString().trim().ifBlank { unsent?.toText()?.trim().orEmpty() }
                Conversation(id = id, title = title.take(60))
            }
        }

    fun chatModelId(conversation: Conversation): ModelKey? = conversation.selectedModelId ?: models.chatModelId

    fun selectChatModel(id: String, modelId: ModelKey) = changeConversation(id) {
        val conversation = conversations.firstOrNull { it.id == id }
        if (conversation == null) {
            chatUiState(id).draftModelId = modelId
        } else if (conversation.selectedModelId != modelId) {
            saveConversationMetadata(conversation, modelSelection = modelId)
        }
    }
    val assistant: AssistantPickerItem
        get() = settings.assistants.firstOrNull { it.id == settings.assistantId } ?: settings.assistants.first()
    val modelProviders: List<ModelProvider>
        get() = providers.map { ModelProvider(it.id.toString(), it.name, it.models, it.enabled) }
    val quickMessages: List<QuickMessage>
        get() = collection(Destination.QuickMessages).map { id ->
            QuickMessage(Uuid.parse(id), fieldValue("item/$id/name").orEmpty(), fieldValue("item/$id/content").orEmpty())
        }

    private fun updateSettings(transform: (FrontendSettings) -> FrontendSettings) {
        scope.launch(start = CoroutineStart.UNDISPATCHED) {
            settingsStore.update { latest -> transform(latest).also { settings = it } }
        }
    }

    fun saveDisplay(value: DisplaySetting) {
        updateSettings { it.copy(display = value) }
    }

    fun saveColorMode(value: ColorMode) {
        themePreferences.edit().putString(COLOR_MODE_KEY, value.name).apply()
    }

    fun saveTheme(value: ThemePickerState) {
        updateSettings { it.copy(theme = value) }
    }

    fun saveAmoled(value: Boolean) {
        themePreferences.edit().putBoolean(AMOLED_KEY, value).apply()
    }

    fun saveProviders(values: List<ProviderSetting>) {
        updateSettings { it.copy(providers = values) }
    }

    fun updateModels(transform: (DefaultModels) -> DefaultModels) {
        updateSettings { it.copy(models = transform(it.models)) }
    }

    fun updatePrompts(transform: (PromptPreferences) -> PromptPreferences) {
        updateSettings { it.copy(prompts = transform(it.prompts)) }
    }

    fun saveAutoCompress(value: Boolean) {
        updateSettings { it.copy(autoCompress = value) }
    }

    fun saveCompressThreshold(value: Float) {
        updateSettings { it.copy(compressThreshold = value) }
    }

    fun savePlaybackSpeed(value: Float) {
        updateSettings { it.copy(playbackSpeed = value) }
    }

    fun selectAssistant(value: AssistantPickerItem) {
        updateSettings { it.copy(assistantId = value.id) }
    }

    fun saveAssistant(value: AssistantPickerItem) {
        updateSettings { latest ->
            val assistants = latest.assistants.toMutableList()
            val index = assistants.indexOfFirst { it.id == value.id }
            if (index >= 0) assistants[index] = value else assistants.add(value)
            latest.copy(assistants = assistants)
        }
    }

    fun fieldValue(key: String): String? = fileEdits[key] ?: settings.fields[key]

    fun setField(key: String, value: String) {
        if (key.startsWith("memory/") || key.endsWith("/memory/files")) {
            fileEdits[key] = value
        } else {
            updateSettings { it.copy(fields = it.fields + (key to value)) }
        }
    }

    fun updateChatReasoningLevel(conversationId: String, level: ReasoningLevel) {
        val conversation = conversations.firstOrNull { it.id == conversationId }
        if (conversation?.reasoningLevel != null) {
            updateConversation(conversationId) { it.copy(reasoningLevel = level) }
        } else {
            saveAssistant(assistant.copy(reasoningLevel = level))
        }
    }

    fun backendModelConfig(
        modelKey: ModelKey? = models.chatModelId,
        reasoningLevel: ReasoningLevel = ReasoningLevel.AUTO,
    ): BackendModelConfig? {
        if (modelKey == null) return null
        val provider = providers.firstOrNull { it.enabled && it.id.toString() == modelKey.connectionId } ?: return null
        if (modelKey.modelId.isBlank()) return null
        val model = provider.models.firstOrNull { it.id == modelKey } ?: return null
        val apiKeyProvider = provider as? ProviderSetting.ApiKey ?: return null
        val protocol = when (provider) {
            is ProviderSetting.OpenAI -> if (provider.useResponseApi) "responses" else "chat_completions"
            is ProviderSetting.Google -> if (!provider.vertexAI && !provider.useInteractionsApi) "gemini" else return null
            is ProviderSetting.Claude -> "anthropic_messages"
            else -> return null
        }
        val scope = apiKeyProvider.modelMetadataScope()
        val discovered = model.metadataFor(scope)
        val overrides = model.capabilitiesFor(scope)
        val abilities = model.abilitiesFor(scope)
        val tools = ModelAbility.TOOL in abilities
        val reasoning = ModelAbility.REASONING in abilities
        return BackendModelConfig(
            connectionId = modelKey.connectionId,
            protocol = protocol,
            apiKey = apiKeyProvider.modelApiKey(),
            baseUrl = apiKeyProvider.baseUrl.trim(),
            modelId = modelKey.modelId,
            modelDisplayName = model.displayName.ifBlank { modelKey.modelId },
            reasoningLevel = reasoningLevel.takeIf { reasoning },
            inputModalities = model.inputModalities,
            contextWindowTokens = model.contextLength?.takeIf { it > 0 },
            maxInputTokens = discovered?.maxInputTokens,
            maxOutputTokens = discovered?.maxOutputTokens,
            capabilities = overrides.copy(
                supportsToolCalls = tools,
                supportsReasoning = reasoning,
                supportsParallelToolCalls = overrides.supportsParallelToolCalls.takeIf { tools },
            ),
            headers = apiKeyProvider.customHeaders.filter { it.name.isNotBlank() }
                .associate { it.name.trim().lowercase() to it.value },
        )
    }

    fun isBackendTurnActive(conversationId: String): Boolean = activeTurns.containsKey(conversationId)

    fun activeModelConfig(conversationId: String): BackendModelConfig? = activeTurns[conversationId]?.config

    fun isPreparingTurn(conversationId: String): Boolean = conversationId in preparingTurns

    fun failedForegroundInput(conversationId: String): UIMessage? = failedForegroundInputs[conversationId]

    fun hasUnconfirmedTurn(conversationId: String): Boolean = conversationId in unconfirmedTurns

    fun outgoingUserMessages(conversationId: String): List<OutgoingUserMessage> =
        pendingInputs.values.filter { it.conversationId == conversationId }.map { it.outgoing }
            .sortedBy { it.message.createdAt }

    private fun trackInput(conversationId: String, turn: BackendTurn, message: UIMessage, appended: Boolean) {
        pendingInputs[message.id] = PendingInput(conversationId, turn.id, turn.config, OutgoingUserMessage(message, appended))
    }

    private fun updateInputDelivery(messageId: String, delivery: UserMessageDelivery) {
        val pending = pendingInputs[messageId] ?: return
        pendingInputs[messageId] = pending.copy(outgoing = pending.outgoing.copy(delivery = delivery))
    }

    fun startBackendTurn(conversation: Conversation, message: UIMessage, config: BackendModelConfig) {
        val conversationId = conversation.id
        if (isBackendTurnActive(conversationId) || !hasLoadedMessages(conversationId)) return
        val turn = BackendTurn(Uuid.random().toString(), config)
        val stored = conversations.any { it.id == conversationId }
        trackInput(conversationId, turn, message, appended = false)
        activeTurns[conversationId] = turn
        preparingTurns[conversationId] = true
        failedForegroundInputs.remove(conversationId)
        backendErrors.remove(conversationId)
        generation.retain(turn.id)
        scope.launch(start = CoroutineStart.UNDISPATCHED) {
            var awaitingAdmission = false
            var recoveryConversation = conversation
            fun releaseAdmissionLock() {
                if (awaitingAdmission) {
                    awaitingAdmission = false
                    conversationLock.unlock()
                }
            }
            try {
                try {
                    generation.awaitForeground()
                } catch (error: IOException) {
                    if (!turn.deleted) {
                        pendingInputs.remove(message.id)
                        failedForegroundInputs[conversationId] = message
                        backendErrors[conversationId] = error.message ?: "无法启动聊天前台服务"
                    }
                    return@launch
                }
                preparingTurns.remove(conversationId)
                conversationLock.lock()
                awaitingAdmission = true
                val cached = conversations.firstOrNull { it.id == conversationId }
                if (turn.deleted || (stored && cached == null)) return@launch
                val currentConversation = cached ?: conversation(conversationId)
                val submission = conversation.copy(
                    workspaceId = currentConversation.workspaceId,
                    selectedModelId = currentConversation.selectedModelId ?: config.modelKey,
                )
                recoveryConversation = submission
                val missedEvents = backendClient.streamTurn(
                    config, submission, turn.id, message, onSubmitted = { input ->
                        val latest = conversations.firstOrNull { it.id == conversationId } ?: submission
                        cacheConversation(latest.copy(
                            title = latest.title.ifBlank { conversation.title },
                            reasoningLevel = conversation.reasoningLevel,
                            selectedModelId = submission.selectedModelId,
                            messages = if (latest.messages.any { it.id == message.id }) {
                                latest.messages
                            } else {
                                latest.messages + message
                            },
                        ))
                        pendingInputs.remove(message.id)
                        loadedMessages[conversationId] = true
                        turn.admitted = true
                        turn.submitted.complete(input)
                        releaseAdmissionLock()
                    },
                ) { event -> handleBackendEvent(conversationId, turn, event) }
                turn.needsRecovery = turn.needsRecovery || missedEvents
                turn.needsOutcomeCheck = turn.needsOutcomeCheck || missedEvents
            } catch (error: CancellationException) {
                throw error
            } catch (error: BackendRequestRejected) {
                updateInputDelivery(message.id, UserMessageDelivery.Rejected)
                if (!turn.deleted) backendErrors[conversationId] = error.message ?: "发送被拒绝"
            } catch (error: Exception) {
                updateInputDelivery(message.id, UserMessageDelivery.Unconfirmed)
                turn.assistant.clearDrafts()
                updateAssistantReply(conversationId, turn)
                backendConnected = false
                if (!turn.deleted) backendErrors[conversationId] = error.message ?: "无法连接后端"
                turn.needsRecovery = true
                turn.needsOutcomeCheck = true
            } finally {
                releaseAdmissionLock()
                try {
                    if (turn.needsRecovery) {
                        conversationLock.withLock {
                            if (turn.deleted) return@withLock
                            var needsHistory = turn.needsRecovery
                            if (turn.needsOutcomeCheck) {
                                val event = confirmTurn(conversationId, turn.id)
                                if (event != null) {
                                    handleBackendEvent(conversationId, turn, event)
                                    needsHistory = !turn.admitted || turn.needsRecovery
                                }
                            }
                            if (needsHistory) loadStoredMessages(conversationId, recovery = recoveryConversation)
                            reconcileInputDelivery(conversationId, recovery = recoveryConversation)
                        }
                    }
                } catch (error: CancellationException) {
                    throw error
                } catch (error: Exception) {
                    loadedMessages.remove(conversationId)
                    if (conversationId !in backendErrors) backendErrors[conversationId] = error.message ?: "无法恢复对话"
                } finally {
                    turn.submitted.complete(null)
                    preparingTurns.remove(conversationId)
                    if (activeTurns[conversationId] === turn) activeTurns.remove(conversationId)
                    turn.finished.complete(Unit)
                    generation.release(turn.id)
                }
            }
        }
    }

    fun appendBackendInput(conversationId: String, message: UIMessage) {
        val initial = activeTurns[conversationId] ?: return
        if (isPreparingTurn(conversationId)) return
        trackInput(conversationId, initial, message, appended = true)
        generation.retain(message.id)
        scope.launch {
            pendingInputLock.withLock {
                var turn = initial
                try {
                    while (true) {
                        val input = turn.submitted.await()
                        if (initial.deleted || turn.deleted || message.id !in pendingInputs) return@withLock
                        if (input != null && input.queue(message)) {
                            updateInputDelivery(message.id, UserMessageDelivery.Queued)
                            return@withLock
                        }
                        turn.finished.await()
                        if (initial.deleted || turn.deleted || message.id !in pendingInputs) return@withLock
                        val next = activeTurns[conversationId]
                        if (next == null) {
                            val conversation = conversations.firstOrNull { it.id == conversationId }
                            if (conversation != null && hasLoadedMessages(conversationId)) {
                                startBackendTurn(conversation, message, initial.config)
                            } else {
                                updateInputDelivery(message.id, UserMessageDelivery.Rejected)
                            }
                            return@withLock
                        }
                        turn = next
                        trackInput(conversationId, turn, message, appended = true)
                    }
                } catch (error: CancellationException) {
                    throw error
                } catch (error: BackendRequestRejected) {
                    updateInputDelivery(message.id, UserMessageDelivery.Rejected)
                    if (!turn.deleted) backendErrors[conversationId] = error.message ?: "追加消息被拒绝"
                } catch (error: Exception) {
                    updateInputDelivery(message.id, UserMessageDelivery.Unconfirmed)
                    if (!turn.deleted) refreshInputDelivery(conversationId)
                } finally {
                    generation.release(message.id)
                }
            }
        }
    }

    fun refreshInputDelivery(id: String, recovery: Conversation? = null) = changeConversation(id) {
        reconcileInputDelivery(id, recovery = recovery?.takeIf { activeTurns[id] == null })
    }

    fun retryUserMessage(conversation: Conversation, messageId: String) {
        val pending = pendingInputs[messageId] ?: return
        if (pending.conversationId != conversation.id || pending.outgoing.delivery != UserMessageDelivery.Rejected) return
        if (isBackendTurnActive(conversation.id)) {
            appendBackendInput(conversation.id, pending.outgoing.message)
        } else {
            startBackendTurn(conversation, pending.outgoing.message, pending.config)
        }
    }

    private suspend fun reconcileInputDelivery(id: String, recovery: Conversation? = null) {
        var reload = false
        for ((messageId, pending) in pendingInputs.toMap()) {
            if (pending.conversationId != id || pending.outgoing.delivery != UserMessageDelivery.Unconfirmed) continue
            val delivery = try {
                backendClient.inputDelivery(id, pending.turnId, messageId)
            } catch (error: CancellationException) {
                throw error
            } catch (_: Exception) {
                null
            }
            if (pendingInputs[messageId] != pending) continue
            when (delivery) {
                "missing" -> {
                    updateInputDelivery(messageId, UserMessageDelivery.Rejected)
                    if (!pending.outgoing.appended && unconfirmedTurns[id] == pending.turnId) {
                        unconfirmedTurns.remove(id)
                    }
                }
                "queued" -> updateInputDelivery(messageId, UserMessageDelivery.Queued)
                "committed" -> reload = true
            }
        }
        if (reload) {
            val conversation = recovery ?: conversations.firstOrNull { it.id == id }?.takeIf { activeTurns[id] == null }
            if (conversation != null) loadStoredMessages(id, recovery = conversation)
        }
    }

    fun cancelBackendTurn(conversationId: String) {
        val turn = activeTurns[conversationId] ?: return
        scope.launch {
            if (turn.submitted.await() == null || activeTurns[conversationId] !== turn) return@launch
            try {
                backendClient.cancelTurn(conversationId, turn.id)
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (activeTurns[conversationId] === turn) {
                    backendErrors[conversationId] = error.message ?: "取消后端请求失败"
                }
            }
        }
    }

    private fun handleBackendEvent(conversationId: String, turn: BackendTurn, event: TermuxTurnEvent) {
        if (turn.deleted || event.turnId != turn.id || event.threadId != conversationId) return
        if (event is TermuxTurnEvent.ResponseEnd) {
            val stats = event.stats ?: return
            if (!turn.responseRevisions.add(stats.revision)) return
            val assistantId = event.assistantId ?: turn.id
            if (assistantId == turn.assistant.id) {
                val draft = turn.assistant
                if (stats.revision > (draft.stats?.revision ?: 0)) {
                    draft.stats = stats
                    updateAssistantReply(conversationId, turn)
                }
            } else {
                val conversation = conversations.firstOrNull { it.id == conversationId } ?: return
                val index = conversation.messages.indexOfLast { it.id == assistantId }
                val message = conversation.messages.getOrNull(index) ?: return
                if (stats.revision > (message.generationStats?.revision ?: 0)) {
                    val messages = conversation.messages.toMutableList()
                    messages[index] = message.copy(generationStats = stats)
                    cacheConversation(conversation.copy(messages = messages))
                }
            }
            return
        }
        val draft = turn.assistant(event.assistantId)
        when (event) {
            is TermuxTurnEvent.Started -> backendConnected = true
            is TermuxTurnEvent.UserMessageAppended -> {
                val conversation = conversations.firstOrNull { it.id == conversationId } ?: return
                val message = event.display ?: UIMessage.user(event.text).copy(id = event.messageId)
                if (conversation.messages.none { it.id == message.id }) {
                    cacheConversation(conversation.copy(messages = conversation.messages + message))
                }
                if (pendingInputs[event.messageId]?.conversationId == conversationId) pendingInputs.remove(event.messageId)
                return
            }
            is TermuxTurnEvent.AssistantTextDelta -> draft.appendTextDelta(event.messageId, event.text)
            is TermuxTurnEvent.AssistantTextReset -> draft.resetText(event.messageId)
            is TermuxTurnEvent.AssistantMessage -> draft.finishText(event.messageId, event.text)
            is TermuxTurnEvent.ToolCall -> draft.addTool(event)
            is TermuxTurnEvent.ToolOutput -> draft.finishTool(event)
            is TermuxTurnEvent.Completed -> {
                turn.needsRecovery = pendingInputs.values.any { it.conversationId == conversationId && it.turnId == turn.id } ||
                    event.responseCount?.let { it != turn.responseRevisions.size } == true
                val messages = conversations.firstOrNull { it.id == conversationId }?.messages.orEmpty()
                if (draft.visibleParts().isNotEmpty() || messages.any { it.id == draft.id }) return
                draft.finishText(null, event.text)
            }
            is TermuxTurnEvent.Failed -> {
                turn.needsRecovery = true
                draft.clearDrafts()
                backendErrors[conversationId] = event.description()
            }
            is TermuxTurnEvent.SettlementUnknown -> {
                turn.needsRecovery = true
                turn.needsOutcomeCheck = true
                draft.clearDrafts()
                backendErrors[conversationId] = "数据库写入失败，轮次结果尚未确认"
            }
            is TermuxTurnEvent.Cancelled -> {
                turn.needsRecovery = true
                draft.clearDrafts()
                backendErrors[conversationId] = "请求已取消"
            }
            is TermuxTurnEvent.ResponseEnd, is TermuxTurnEvent.CleanupFinished -> Unit
        }
        updateAssistantReply(conversationId, turn)
    }

    private fun updateAssistantReply(conversationId: String, turn: BackendTurn) {
        val draft = turn.assistant
        val conversation = conversations.firstOrNull { it.id == conversationId } ?: return
        val index = conversation.messages.indexOfLast { it.id == draft.id }
        val existing = conversation.messages.getOrNull(index)
        val parts = draft.visibleParts()
        val currentStats = existing?.generationStats
        val stats = draft.stats?.takeIf { it.revision > (currentStats?.revision ?: 0) } ?: currentStats
        if ((existing == null && parts.isEmpty()) || (parts == existing?.parts && stats == currentStats)) return
        val messages = conversation.messages.toMutableList().apply {
            if (existing == null) {
                add(UIMessage.assistant("").copy(
                    id = draft.id,
                    parts = parts,
                    generationStats = stats,
                    modelId = turn.config.modelKey,
                    modelSnapshot = ModelSnapshot(turn.config.modelId, turn.config.modelDisplayName),
                ))
            } else if (parts.isEmpty()) {
                removeAt(index)
            } else {
                set(index, existing.copy(parts = parts, generationStats = stats))
            }
        }
        cacheConversation(conversation.copy(messages = messages))
    }

    fun collection(destination: Destination): List<String> = settings.collections[destination.name].orEmpty()

    fun saveCollection(destination: Destination, values: List<String>, vararg fields: Pair<String, String>) {
        updateSettings {
            it.copy(
                collections = it.collections + (destination.name to values),
                fields = it.fields + fields,
            )
        }
    }

    private fun cacheConversation(conversation: Conversation) {
        val existing = conversations.indexOfFirst { it.id == conversation.id }
        if (existing >= 0) conversations[existing] = conversation else conversations.add(0, conversation)
    }

    suspend fun loadConversationIndex(reinstallDependencies: Boolean) {
        val (savedWorkspaces, savedConversations) = backendClient.prepare(reinstallDependencies)
        val stored = savedConversations.map { row ->
            Conversation(
                id = requireNotNull(row.string("id")),
                title = row.string("title").orEmpty(),
                pinned = row.string("pinned") == "1",
                reasoningLevel = ReasoningLevel.entries.firstOrNull { it.name == row.string("reasoning_level") },
                preview = row.string("preview"),
                workspaceId = row.string("workspace_id"),
                selectedModelId = row.modelKey("model_selection"),
            )
        }
        workspaces.clear()
        workspaces.addAll(savedWorkspaces)
        conversations.clear()
        conversations.addAll(stored)
        loadedMessages.clear()
    }

    fun hasLoadedMessages(id: String): Boolean =
        loadedMessages[id] == true || conversations.none { it.id == id }

    suspend fun findMessagePreviews(query: String?): Map<String, List<String>> =
        backendClient.findMessages(query).groupBy(
            keySelector = { requireNotNull(it.string("thread_id")) },
            valueTransform = { it.string("preview").orEmpty() },
        )

    suspend fun loadMessages(id: String) {
        try {
            conversationLock.withLock {
                loadStoredMessages(id)
                reconcileInputDelivery(id)
            }
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            backendErrors[id] = error.message ?: "无法读取对话"
        }
    }

    fun retryMessages(id: String) {
        dismissBackendError(id)
        scope.launch { loadMessages(id) }
    }

    fun dismissBackendError(id: String) {
        backendErrors.remove(id)
    }

    private suspend fun confirmTurn(id: String, turnId: String): TermuxTurnEvent? {
        val event = try {
            backendClient.turnOutcome(id, turnId)
        } catch (error: CancellationException) {
            throw error
        } catch (_: Exception) {
            null
        }
        when (event) {
            null, is TermuxTurnEvent.SettlementUnknown -> {
                unconfirmedTurns[id] = turnId
                if (id !in backendErrors) backendErrors[id] = "轮次结果尚未确认"
            }
            else -> {
                if (unconfirmedTurns[id] == turnId) unconfirmedTurns.remove(id)
                when (event) {
                    is TermuxTurnEvent.Completed -> backendErrors.remove(id)
                    is TermuxTurnEvent.Failed -> backendErrors[id] = event.description()
                    is TermuxTurnEvent.Cancelled -> backendErrors[id] = "请求已取消"
                    else -> Unit
                }
            }
        }
        return event
    }

    fun retryTurnOutcome(id: String) = changeConversation(id) {
        if (isBackendTurnActive(id)) return@changeConversation
        val turnId = unconfirmedTurns[id] ?: return@changeConversation
        val conversation = conversations.firstOrNull { it.id == id } ?: return@changeConversation
        confirmTurn(id, turnId)
        loadStoredMessages(id, recovery = conversation)
        reconcileInputDelivery(id)
    }

    private fun TermuxTurnEvent.Failed.description(): String = when {
        outcomeUnknown -> "模型请求结果未知 ($error)"
        code == "max_output_tokens" -> "模型达到输出上限，回复已截断"
        error == "image_input" -> reason ?: "无法读取聊天图片"
        else -> error
    }

    private suspend fun loadStoredMessages(id: String, recovery: Conversation? = null) {
        if (recovery == null && hasLoadedMessages(id)) return
        val rows = backendClient.readConversation(id)
        val messages = mutableListOf<UIMessage>()
        val favorites = mutableSetOf<String>()
        var header: JsonObject? = null
        var turn: AssistantDraft? = null
        var stats: GenerationStats? = null
        var userText = ""

        fun finishMessage() {
            val row = header ?: return
            val messageId = requireNotNull(row.string("id"))
            val display = row["display"] as? JsonObject
            val message = if (display != null) {
                Json.decodeFromJsonElement(UIMessage.serializer(), display)
            } else {
                val generated = if (row.string("role") == "user") {
                    UIMessage.user(userText)
                } else {
                    val parts = requireNotNull(turn).visibleParts()
                    if (parts.isEmpty()) return
                    UIMessage.assistant("").copy(parts = parts)
                }
                generated.copy(id = messageId, createdAt = LocalDateTime.parse(requireNotNull(row.string("created_at"))))
            }
            val modelId = message.modelId ?: row.modelKey("model_selection")
            val modelSnapshot = message.modelSnapshot ?: modelId?.let { key ->
                row.string("model_display_name")?.takeIf { it.isNotBlank() }?.let { ModelSnapshot(key.modelId, it) }
            }
            messages.add(message.copy(
                generationStats = stats ?: turn?.let { GenerationStats() },
                modelId = modelId,
                modelSnapshot = modelSnapshot,
            ))
            if (row.string("favorite") == "1") favorites.add(messageId)
        }

        for (row in rows) {
            val next = row["message"] as? JsonObject
            val warning = row["recovery_warning"] as? JsonObject
            if (warning?.string("code") == "pending_input_conflict") {
                val ids = (warning["message_ids"] as? JsonArray).orEmpty().joinToString { it.jsonPrimitive.content }
                val detail = "历史追加消息 ID 冲突，无法恢复：$ids"
                val previous = backendErrors[id]
                if (previous?.lineSequence()?.contains(detail) != true) {
                    backendErrors[id] = listOfNotNull(previous, detail).joinToString("\n")
                }
            } else if (next != null) {
                finishMessage()
                header = next
                stats = null
                turn = if (next.string("role") == "assistant" && next["display"] !is JsonObject) {
                    AssistantDraft(requireNotNull(next.string("id")))
                } else null
                userText = ""
            } else if (row["user_text"] is JsonPrimitive) {
                userText = row.string("user_text").orEmpty()
            } else if (row["stats"] is JsonObject) {
                stats = Json.decodeFromJsonElement(GenerationStats.serializer(), row.getValue("stats"))
            } else if (row["event"] is JsonObject) {
                val draft = requireNotNull(turn)
                when (val event = TermuxTurnEvent.decode(row.getValue("event").toString())) {
                    is TermuxTurnEvent.AssistantMessage -> draft.finishText(event.messageId, event.text)
                    is TermuxTurnEvent.ToolCall -> draft.addTool(event)
                    is TermuxTurnEvent.ToolOutput -> draft.finishTool(event)
                    else -> Unit
                }
            }
        }
        finishMessage()
        val conversation = conversations.firstOrNull { it.id == id } ?: recovery?.takeIf { rows.isNotEmpty() } ?: return
        val currentStats = if (recovery != null) conversation.messages.mapNotNull { message ->
            message.generationStats?.let { message.id to it }
        }.toMap() else emptyMap()
        cacheConversation(conversation.copy(messages = messages.map { message ->
            val current = currentStats[message.id]
            if (current != null && current.revision > (message.generationStats?.revision ?: 0)) {
                message.copy(generationStats = current)
            } else message
        }, favoriteMessageIds = favorites))
        for (message in messages) {
            if (pendingInputs[message.id]?.conversationId == id) pendingInputs.remove(message.id)
        }
        loadedMessages[id] = true
    }

    private fun <T> changeConversation(id: String?, change: suspend () -> T) =
        scope.async(start = CoroutineStart.UNDISPATCHED) {
            try {
                conversationLock.withLock { change() }
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                if (id == null) workspaceError = error.message ?: "无法保存工作区"
                else backendErrors[id] = error.message ?: "无法保存对话"
                null
            }
        }

    fun clearWorkspaceError() {
        workspaceError = null
    }

    fun saveWorkspace(id: String?, name: String) = changeConversation(null) {
        val workspace = Workspace(id ?: Uuid.random().toString(), name.trim())
        backendClient.saveWorkspace(workspace)
        val index = workspaces.indexOfFirst { it.id == workspace.id }
        if (index == -1) workspaces.add(workspace) else workspaces[index] = workspace
        workspace.id
    }

    fun deleteWorkspace(id: String) = changeConversation(null) {
        backendClient.deleteWorkspace(id)
        workspaces.removeAll { it.id == id }
        for (index in conversations.indices) {
            val conversation = conversations[index]
            if (conversation.workspaceId == id) conversations[index] = conversation.copy(workspaceId = null)
        }
        Unit
    }

    fun moveConversation(id: String, workspaceId: String?) = changeConversation(null) {
        check(workspaceId == null || workspaces.any { it.id == workspaceId }) { "工作区不存在" }
        val conversation = conversations.firstOrNull { it.id == id } ?: return@changeConversation
        if (conversation.workspaceId == workspaceId) return@changeConversation
        backendClient.moveConversation(id, workspaceId)
        conversations.firstOrNull { it.id == id }?.let { latest ->
            cacheConversation(latest.copy(workspaceId = workspaceId))
        }
    }

    fun updateConversation(id: String, transform: (Conversation) -> Conversation) = changeConversation(id) {
        val conversation = conversations.firstOrNull { it.id == id } ?: return@changeConversation
        saveConversationMetadata(transform(conversation))
    }

    private suspend fun saveConversationMetadata(updated: Conversation, modelSelection: ModelKey? = null) {
        backendClient.updateConversation(updated, modelSelection)
        conversations.firstOrNull { it.id == updated.id }?.let { latest ->
            cacheConversation(latest.copy(
                title = updated.title,
                pinned = updated.pinned,
                reasoningLevel = updated.reasoningLevel,
                selectedModelId = modelSelection ?: latest.selectedModelId,
            ))
        }
    }

    fun saveMessage(conversation: Conversation, message: UIMessage) = changeConversation(conversation.id) {
        val id = conversation.id
        check(!isBackendTurnActive(id)) { "请等待当前回复结束后再修改消息" }
        val cached = conversations.firstOrNull { it.id == id } ?: conversation
        val old = cached.messages.firstOrNull { it.id == message.id }
        if (old == message) return@changeConversation
        val saved = message.copy(generationStats = null)
        if (old == null && conversation.messages.any { it.id == message.id }) return@changeConversation
        backendClient.saveMessage(cached, saved)
        val messages = if (cached.messages.none { it.id == message.id }) cached.messages + saved else cached.messages.map {
            if (it.id == message.id) saved else it
        }
        cacheConversation(cached.copy(messages = messages))
        loadedMessages[id] = true
        Unit
    }

    fun deleteMessage(id: String, messageId: String) = changeConversation(id) {
        check(!isBackendTurnActive(id)) { "请等待当前回复结束后再修改消息" }
        val conversation = conversations.firstOrNull { it.id == id } ?: return@changeConversation
        backendClient.deleteMessage(id, messageId)
        cacheConversation(conversation.copy(
            messages = conversation.messages.filterNot { it.id == messageId },
            favoriteMessageIds = conversation.favoriteMessageIds - messageId,
        ))
    }

    fun deleteConversation(id: String): Deferred<Unit?> {
        val deletion = activeTurns[id]?.let { Uuid.random().toString() }
        deletion?.let(generation::retain)
        return changeConversation(id) {
            backendClient.deleteConversation(id)
            activeTurns[id]?.deleted = true
            conversations.removeAll { it.id == id }
            chatUiStates.remove(id)
            loadedMessages.remove(id)
            backendErrors.remove(id)
            failedForegroundInputs.remove(id)
            unconfirmedTurns.remove(id)
            pendingInputs.entries.removeAll { it.value.conversationId == id }
            Unit
        }.also { operation ->
            if (deletion != null) scope.launch {
                try {
                    operation.join()
                } finally {
                    generation.release(deletion)
                }
            }
        }
    }

    fun forkConversation(id: String, messageId: String) = changeConversation(id) {
        val source = conversations.firstOrNull { it.id == id } ?: return@changeConversation null
        val forkId = Uuid.random().toString()
        backendClient.forkConversation(id, forkId, messageId)
        cacheConversation(source.copy(id = forkId, messages = emptyList(), favoriteMessageIds = emptySet()))
        forkId
    }

    fun toggleFavorite(id: String, messageId: String) = changeConversation(id) {
        val conversation = conversations.firstOrNull { it.id == id } ?: return@changeConversation
        val favorite = messageId !in conversation.favoriteMessageIds
        backendClient.setFavorite(id, messageId, favorite)
        conversations.firstOrNull { it.id == id }?.let { latest ->
            val favorites = latest.favoriteMessageIds
            cacheConversation(latest.copy(favoriteMessageIds = if (favorite) favorites + messageId else favorites - messageId))
        }
    }

    private fun readColorMode(): ColorMode {
        val name = themePreferences.getString(COLOR_MODE_KEY, null)
        return ColorMode.entries.firstOrNull { it.name == name } ?: ColorMode.SYSTEM
    }

    private companion object {
        const val COLOR_MODE_KEY = "colorMode"
        const val AMOLED_KEY = "amoledDark"
    }
}

