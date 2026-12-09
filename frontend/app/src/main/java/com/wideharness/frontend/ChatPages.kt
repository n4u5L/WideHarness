package com.wideharness.frontend

import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.Button
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.NavigationDrawerItem
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.PermanentDrawerSheet
import androidx.compose.material3.PermanentNavigationDrawer
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import dev.chrisbanes.haze.hazeSource
import dev.chrisbanes.haze.rememberHazeState
import kotlin.uuid.Uuid
import kotlinx.coroutines.launch
import me.rerere.ai.provider.Model
import me.rerere.ai.provider.ModelType
import me.rerere.ai.provider.Modality
import me.rerere.ai.ui.UIMessage
import me.rerere.ai.ui.UIMessagePart
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Codesandbox
import me.rerere.hugeicons.stroke.Camera01
import me.rerere.hugeicons.stroke.Image02
import me.rerere.hugeicons.stroke.InLove
import me.rerere.hugeicons.stroke.Menu03
import me.rerere.hugeicons.stroke.MessageAdd01
import me.rerere.hugeicons.stroke.MoreVertical
import me.rerere.hugeicons.stroke.PaintBoard
import me.rerere.hugeicons.stroke.Rocket01
import me.rerere.hugeicons.stroke.Search01
import me.rerere.hugeicons.stroke.Settings03
import me.rerere.hugeicons.stroke.TransactionHistory
import me.rerere.rikkahub.ui.components.ai.AssistantPicker
import me.rerere.rikkahub.ui.components.ai.ChatInput
import me.rerere.rikkahub.ui.components.ai.ChatTopBarCapsule
import me.rerere.rikkahub.ui.components.ai.ModelSelector
import me.rerere.rikkahub.ui.components.ai.WorkspacePickerItem
import me.rerere.rikkahub.ui.components.ai.WorkspaceSelectSheet
import me.rerere.rikkahub.ui.components.ai.rememberChatAttachmentPickerActions
import me.rerere.rikkahub.ui.components.message.AssistantPresentation
import me.rerere.rikkahub.ui.components.message.ChatMessage
import me.rerere.rikkahub.ui.components.message.MessageNode
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.context.LocalToaster
import me.rerere.rikkahub.ui.pages.chat.MeshGradientBackground
import me.rerere.rikkahub.ui.pages.quickstart.QuickStartHeroCard

@Composable
internal fun ChatPage(state: FrontendState, navigation: Navigation) {
    val conversationId by navigation.conversationId.collectAsState()
    val drawer = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()
    BoxWithConstraints(Modifier.fillMaxSize()) {
        val wide = maxWidth >= 840.dp
        val openDrawer: (() -> Unit)? = if (wide) null else ({ scope.launch { drawer.open() } })
        val content: @Composable () -> Unit = {
            key(conversationId) { ChatContent(state, navigation, conversationId, openDrawer) }
        }
        val drawerContent: @Composable () -> Unit = {
            ChatDrawer(state, navigation, conversationId) { scope.launch { drawer.close() } }
        }
        if (wide) {
            PermanentNavigationDrawer(
                drawerContent = { PermanentDrawerSheet(Modifier.width(300.dp)) { drawerContent() } },
                content = content,
            )
        } else {
            ModalNavigationDrawer(
                drawerState = drawer,
                drawerContent = { ModalDrawerSheet(Modifier.width(300.dp)) { drawerContent() } },
                content = content,
            )
        }
    }
}

@Composable
private fun ChatDrawer(state: FrontendState, navigation: Navigation, currentId: String, close: () -> Unit) {
    val shortcuts: List<Pair<Destination, ImageVector>> = listOf(
        Destination.Workspaces to HugeIcons.Codesandbox,
        Destination.History to HugeIcons.TransactionHistory,
        Destination.Favorite to HugeIcons.InLove,
        Destination.Setting to HugeIcons.Settings03,
    )
    val labels = shortcuts.map { it.first.label() }
    val newChat = Destination.Chat.label()
    val drafts = state.draftConversations
    val draftIds = drafts.mapTo(hashSetOf()) { it.id }
    val recent = (drafts + state.conversations).sortedByDescending { it.pinned }
    Column(Modifier.fillMaxSize().padding(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        LazyColumn(modifier = Modifier.weight(1f), contentPadding = PaddingValues(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            item {
                Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                    Text("WideHarness", Modifier.weight(1f), style = MaterialTheme.typography.titleLargeEmphasized)
                    IconButton(onClick = { close(); navigation.open(Destination.MessageSearch) }) {
                        Icon(HugeIcons.Search01, "搜索消息")
                    }
                }
            }
            item {
                FilledTonalButton(onClick = { close(); navigation.chat(Uuid.random().toString()) }, modifier = Modifier.fillMaxWidth()) {
                    Icon(HugeIcons.MessageAdd01, null)
                    Text(newChat, Modifier.padding(start = 8.dp))
                }
            }
            items(shortcuts.size) { index ->
                val (destination, glyph) = shortcuts[index]
                NavigationDrawerItem(label = { Text(labels[index]) }, selected = false,
                    icon = { Icon(glyph, null) }, onClick = { close(); navigation.open(destination) })
            }
            if (recent.isNotEmpty()) item { Text("最近对话", style = MaterialTheme.typography.labelLarge) }
            items(recent, key = { it.id }) { conversation ->
                val status = when {
                    state.isBackendTurnActive(conversation.id) -> "生成中"
                    conversation.id in draftIds -> "草稿"
                    else -> null
                }
                NavigationDrawerItem(
                    label = { Text(conversation.title.ifBlank { newChat }, maxLines = 1, overflow = TextOverflow.Ellipsis) },
                    selected = conversation.id == currentId,
                    badge = status?.let { { Text(it, style = MaterialTheme.typography.labelSmall) } },
                    onClick = { close(); navigation.chat(conversation.id) },
                )
            }
        }
        AssistantPicker(state.assistant, state.assistants, emptyList(),
            onSelectAssistant = { state.selectAssistant(it); close(); navigation.chat(Uuid.random().toString()) },
            onEditAssistant = { close(); navigation.open(Destination.AssistantDetail, it.id) },
            modifier = Modifier.fillMaxWidth(),
            onClickSetting = { close(); navigation.open(Destination.Assistant) })
    }
}

@Composable
private fun ChatContent(state: FrontendState, navigation: Navigation, conversationId: String, openDrawer: (() -> Unit)?) {
    val conversation = state.conversation(conversationId)
    val chat = remember { state.chatUiState(conversationId) }
    val uiScope = rememberCoroutineScope()
    val input = chat.input
    val haze = rememberHazeState()
    val list = chat.list
    val toaster = LocalToaster.current
    val shareTitle = Destination.ShareHandler.label()
    val newChat = Destination.Chat.label()
    var chatMenu by remember { mutableStateOf(false) }
    var editTitle by remember { mutableStateOf(false) }
    var moreInput by remember { mutableStateOf(false) }
    val attachments = rememberChatAttachmentPickerActions(input) { moreInput = false }
    var showWorkspacePicker by remember { mutableStateOf(false) }
    var actionError by remember { mutableStateOf<String?>(null) }
    val modelProviders = state.modelProviders
    val modelsById = remember(modelProviders) { modelProviders.flatMap { it.models }.associateBy { it.id } }
    val chatModelId = state.chatModelId(conversation)
    val model = chatModelId?.let(modelsById::get)
    val workspace = state.workspaces.firstOrNull { it.id == conversation.workspaceId }
    val reasoningLevel = conversation.reasoningLevel ?: state.assistant.reasoningLevel
    val loading = state.isBackendTurnActive(conversation.id)
    val outgoing = state.outgoingUserMessages(conversation.id)
    val outgoingById = outgoing.associateBy { it.message.id }
    val confirmedIds = conversation.messages.mapTo(hashSetOf()) { it.id }
    val messages = conversation.messages + outgoing.map { it.message }.filterNot { it.id in confirmedIds }
    val messagesLoaded = state.hasLoadedMessages(conversation.id)
    val backendError = state.backendErrors[conversation.id]
    val needsOutcomeCheck = state.hasUnconfirmedTurn(conversation.id)

    LaunchedEffect(conversation.id) { state.loadMessages(conversation.id) }

    val failedInput = state.failedForegroundInput(conversation.id)
    LaunchedEffect(conversation.id, failedInput) {
        if (failedInput != null && input.isEmpty()) input.setContents(failedInput.parts)
    }

    fun send() {
        if (input.isEmpty() || !messagesLoaded || state.isPreparingTurn(conversation.id)) return
        actionError = null
        val messageId = input.editingMessage
        val parts = input.getContents()
        val activeConfig = state.activeModelConfig(conversation.id)
        val config = if (messageId == null) {
            val selectedModelId = state.chatModelId(state.conversation(conversation.id))
            val selected = activeConfig ?: state.backendModelConfig(selectedModelId, reasoningLevel) ?: run {
                actionError = "请在设置中启用服务商并选择受支持的聊天模型"
                return
            }
            if (parts.any { it !is UIMessagePart.Text && it !is UIMessagePart.Image }) {
                actionError = "聊天支持文字和图片"
                return
            }
            if (parts.any { it is UIMessagePart.Image } && Modality.IMAGE !in selected.inputModalities) {
                actionError = "当前模型不支持图片，请选择支持图片的模型"
                return
            }
            selected
        } else {
            null
        }
        if (state.isBackendTurnActive(conversation.id)) {
            if (messageId != null) {
                actionError = "请等待当前回复结束后再修改消息"
                return
            }
            state.appendBackendInput(conversation.id, UIMessage.user("").copy(parts = parts))
            chat.followBottom = true
            input.clearInput()
            return
        }
        if (config != null) {
            val message = UIMessage.user("").copy(parts = parts)
            val title = conversation.title.ifBlank {
                if (message.toText().isBlank()) "图片" else message.summaryAsText(36)
            }
            chat.followBottom = true
            state.startBackendTurn(conversation.copy(title = title, reasoningLevel = reasoningLevel), message, config)
        } else {
            conversation.messages.firstOrNull { it.id == messageId }?.let { message ->
                state.saveMessage(conversation, message.copy(parts = parts))
            }
        }
        input.clearInput()
    }

    if (messagesLoaded && messages.isNotEmpty()) {
        LaunchedEffect(list) {
            snapshotFlow { list.isScrollInProgress to list.canScrollForward }.collect { (scrolling, canScrollForward) ->
                if (scrolling || !canScrollForward) chat.followBottom = !canScrollForward
            }
        }
        val autoFollow = state.display.enableAutoScroll && chat.followBottom && !list.isScrollInProgress
        LaunchedEffect(list, messages, autoFollow) {
            if (!chat.hasScrollPosition || autoFollow) {
                list.requestScrollToItem(messages.size)
                chat.hasScrollPosition = true
            }
        }
    }
    Box(Modifier.fillMaxSize()) {
        val background = Modifier.matchParentSize().hazeSource(haze)
        if (state.fieldValue("assistant/${state.assistant.id}/gradient") == "true") {
            MeshGradientBackground(background)
        } else {
            Surface(background, color = MaterialTheme.colorScheme.background) {}
        }
        Scaffold(
            modifier = Modifier.imePadding(),
            containerColor = Color.Transparent,
            topBar = {
                TopAppBar(
                    colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent),
                    navigationIcon = {
                        if (openDrawer != null) {
                            ChatTopBarCapsule(haze, state.display, true, Modifier.padding(start = 8.dp)) {
                                IconButton(onClick = openDrawer) { Icon(HugeIcons.Menu03, "打开侧栏") }
                            }
                        }
                    },
                    title = {
                        Column {
                            Text(conversation.title.ifBlank { newChat }, style = MaterialTheme.typography.bodyMedium, maxLines = 1, overflow = TextOverflow.Ellipsis)
                            val context = listOfNotNull(workspace?.name, model?.let { "${state.assistant.name} / ${it.displayName}" })
                            if (context.isNotEmpty()) {
                                Text(context.joinToString(" · "), style = MaterialTheme.typography.labelSmall,
                                    maxLines = 1, overflow = TextOverflow.Ellipsis)
                            }
                        }
                    },
                    actions = {
                        ChatTopBarCapsule(haze, state.display, true, Modifier.padding(end = 8.dp)) {
                            IconButton(onClick = { navigation.chat(Uuid.random().toString(), workspace?.id) }) {
                                Icon(HugeIcons.MessageAdd01, newChat)
                            }
                            Box {
                                IconButton(onClick = { chatMenu = true }) { Icon(HugeIcons.MoreVertical, "对话菜单") }
                                DropdownMenu(chatMenu, { chatMenu = false }) {
                                    DropdownMenuItem({ Text("选择工作区") }, { chatMenu = false; showWorkspacePicker = true })
                                    DropdownMenuItem({ Text("重命名") }, { editTitle = true; chatMenu = false }, enabled = conversation.messages.isNotEmpty())
                                    DropdownMenuItem({ Text(if (conversation.pinned) "取消置顶" else "置顶") }, {
                                        state.updateConversation(conversation.id) { it.copy(pinned = !it.pinned) }
                                        chatMenu = false
                                    }, enabled = conversation.messages.isNotEmpty())
                                    DropdownMenuItem({ Text("删除对话") }, {
                                        chatMenu = false
                                        val deletion = state.deleteConversation(conversation.id)
                                        uiScope.launch {
                                            if (deletion.await() != null && navigation.conversationId.value == conversation.id) {
                                                navigation.chat(Uuid.random().toString(), workspace?.id)
                                            }
                                        }
                                    }, enabled = conversation.messages.isNotEmpty())
                                    DropdownMenuItem({ Text(Destination.Setting.title) }, { chatMenu = false; navigation.open(Destination.Setting) })
                                }
                            }
                        }
                    },
                )
            },
            bottomBar = {
                Column {
                    if (messagesLoaded) {
                        val error = if (needsOutcomeCheck) backendError ?: "轮次结果尚未确认" else actionError ?: backendError
                        if (error != null) {
                            ChatErrorNotice(error, Modifier.padding(horizontal = 16.dp, vertical = 4.dp)) {
                                if (needsOutcomeCheck) {
                                    TextButton(onClick = { state.retryTurnOutcome(conversation.id) }, enabled = !loading) {
                                        Text("重试读取结果")
                                    }
                                } else {
                                    TextButton(onClick = {
                                        if (actionError != null) actionError = null
                                        else state.dismissBackendError(conversation.id)
                                    }) { Text("关闭") }
                                }
                            }
                        }
                    }
                    ChatInput(
                        state = input,
                        loading = loading,
                        allowPastingTextAsFile = false,
                        quickMessages = state.quickMessages,
                        modelPicker = {
                            ModelSelector(chatModelId, modelProviders, ModelType.CHAT, onlyIcon = true,
                                onOpenProvider = { navigation.open(Destination.SettingProviderDetail, it.id) },
                                onSelect = { selected -> state.selectChatModel(conversation.id, selected.id) })
                        },
                        reasoningLevel = state.backendModelConfig(chatModelId, reasoningLevel)?.reasoningLevel,
                        onReasoningLevelChange = { state.updateChatReasoningLevel(conversation.id, it) },
                        hazeState = haze,
                        onMoreClick = { moreInput = true },
                        onCancelClick = { state.cancelBackendTurn(conversation.id) },
                        onSendClick = ::send,
                        onLongSendClick = ::send,
                    )
                }
            },
        ) { padding ->
            Box(Modifier.fillMaxSize().padding(padding)) {
                if (!messagesLoaded) {
                    if (backendError == null) {
                        androidx.compose.material3.CircularProgressIndicator(Modifier.align(Alignment.Center))
                    } else {
                        ChatErrorNotice(backendError, Modifier.align(Alignment.Center).padding(16.dp)) {
                            TextButton(onClick = { state.retryMessages(conversation.id) }) { Text("重试读取对话") }
                        }
                    }
                } else if (messages.isEmpty()) {
                    if (model == null) QuickStartHeroCard(
                        title = "配置聊天模型",
                        description = "选择模型供应商和默认聊天模型。",
                        icon = { Icon(HugeIcons.Rocket01, null, Modifier.size(28.dp), tint = MaterialTheme.colorScheme.onPrimary) },
                        modifier = Modifier.padding(16.dp),
                    ) {
                        Button(onClick = { navigation.open(Destination.QuickStart) }, modifier = Modifier.align(Alignment.End)) {
                            Text(Destination.QuickStart.label())
                        }
                    }
                } else {
                    LazyColumn(Modifier.fillMaxSize(), state = list, contentPadding = PaddingValues(16.dp)) {
                        itemsIndexed(messages, key = { _, message -> message.id }) { index, message ->
                            val lastMessage = index == conversation.messages.lastIndex
                            val pending = outgoingById[message.id]?.takeUnless { message.id in confirmedIds }
                            ChatMessage(
                                node = MessageNode(listOf(message)),
                                modifier = Modifier.padding(top = if (index == 0) 0.dp else 18.dp),
                                loading = loading && lastMessage,
                                model = message.snapshotModel() ?: message.modelId?.let { modelsById[it] ?: Model(id = it) },
                                assistant = AssistantPresentation(state.assistant.name),
                                lastMessage = lastMessage,
                                onFork = {
                                    val fork = state.forkConversation(conversation.id, message.id)
                                    uiScope.launch {
                                        val id = fork.await()
                                        if (id != null && navigation.conversationId.value == conversation.id) navigation.chat(id)
                                    }
                                },
                                onRegenerate = null,
                                onEdit = {
                                    if (state.isBackendTurnActive(conversation.id)) {
                                        actionError = "请等待当前回复结束后再修改消息"
                                    } else {
                                        actionError = null
                                        input.editingMessage = message.id
                                        input.setContents(message.parts)
                                    }
                                },
                                onShare = { navigation.open(Destination.ShareHandler, message.id); toaster.show(shareTitle) },
                                onDelete = { state.deleteMessage(conversation.id, message.id) },
                                onUpdate = { node ->
                                    state.saveMessage(conversation, node.messages[node.selectIndex])
                                },
                                isFavorite = message.id in conversation.favoriteMessageIds,
                                onToggleFavorite = { state.toggleFavorite(conversation.id, message.id) },
                                onOpenAttachment = { actionError = "无法打开此附件" },
                                deliveryStatus = if (pending == null) null else {
                                    {
                                        when (pending.delivery) {
                                            UserMessageDelivery.Unconfirmed -> TextButton(
                                                onClick = { state.refreshInputDelivery(conversation.id, conversation) },
                                            ) { Text("发送状态未确认 · 核对") }
                                            UserMessageDelivery.Rejected -> TextButton(
                                                onClick = { state.retryUserMessage(conversation, message.id) },
                                                enabled = !state.isPreparingTurn(conversation.id),
                                            ) { Text("未发送 · 重试") }
                                            UserMessageDelivery.Submitting, UserMessageDelivery.Queued -> {
                                                if (pending.appended) {
                                                    Icon(
                                                        HugeIcons.MessageAdd01,
                                                        contentDescription = "追加消息待处理",
                                                        modifier = Modifier.size(16.dp),
                                                        tint = MaterialTheme.colorScheme.onSurfaceVariant,
                                                    )
                                                } else {
                                                    Text(
                                                        "发送中",
                                                        style = MaterialTheme.typography.labelSmall,
                                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                                    )
                                                }
                                            }
                                        }
                                    }
                                },
                            )
                        }
                        item { Spacer(Modifier.height(1.dp)) }
                    }
                }
            }
        }
    }
    if (editTitle) EntryDialog("编辑对话标题", "标题", conversation.title, { editTitle = false }) {
        state.updateConversation(conversation.id) { conversation -> conversation.copy(title = it) }
    }
    if (moreInput) ModalBottomSheet(onDismissRequest = { moreInput = false }) {
        val pageTitle = Destination.QuickMessages.label()
        val workspaceTitle = Destination.Workspaces.label()
        CardGroup(Modifier.padding(16.dp)) {
            link("相册", icon = HugeIcons.Image02, action = attachments.onPickImage)
            link("拍照", icon = HugeIcons.Camera01, action = attachments.onTakePicture)
            link("画板", icon = HugeIcons.PaintBoard, action = attachments.onSketch)
            link(pageTitle) { moreInput = false; navigation.open(Destination.QuickMessages) }
            link(workspaceTitle, workspace?.name) { moreInput = false; showWorkspacePicker = true }
            link("对话系统提示词") { moreInput = false; navigation.open(Destination.AssistantPrompt, state.assistant.id) }
        }
    }
    if (showWorkspacePicker) WorkspaceSelectSheet(
        selectedWorkspaceId = workspace?.id,
        workspaces = state.workspaces.map { WorkspacePickerItem(it.id, it.name) },
        onSelect = { workspaceId ->
            showWorkspacePicker = false
            if (state.conversations.any { it.id == conversation.id }) {
                state.moveConversation(conversation.id, workspaceId)
            } else {
                navigation.setDraftWorkspace(workspaceId)
            }
        },
        onManage = { showWorkspacePicker = false; navigation.open(Destination.Workspaces) },
        onDismiss = { showWorkspacePicker = false },
    )
}

@Composable
private fun ChatErrorNotice(message: String, modifier: Modifier, action: @Composable () -> Unit) {
    Surface(
        modifier = modifier.fillMaxWidth(),
        shape = MaterialTheme.shapes.medium,
        color = MaterialTheme.colorScheme.errorContainer,
        contentColor = MaterialTheme.colorScheme.onErrorContainer,
    ) {
        Column(Modifier.padding(horizontal = 12.dp, vertical = 4.dp)) {
            SelectionContainer {
                Text(
                    message,
                    modifier = Modifier.padding(top = 8.dp).heightIn(max = 96.dp).verticalScroll(rememberScrollState()),
                    style = MaterialTheme.typography.bodySmall,
                )
            }
            Box(Modifier.align(Alignment.End)) { action() }
        }
    }
}

@Composable
internal fun ConversationPage(state: FrontendState, navigation: Navigation, destination: Destination) {
    var query by remember { mutableStateOf("") }
    var matches by remember { mutableStateOf(emptyMap<String, List<String>>()) }
    var reading by remember { mutableStateOf(false) }
    var readError by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(destination, query) {
        matches = emptyMap()
        readError = null
        if (destination == Destination.Favorite || (destination == Destination.MessageSearch && query.isNotBlank())) {
            reading = true
            try {
                if (destination == Destination.MessageSearch) kotlinx.coroutines.delay(200)
                matches = state.findMessagePreviews(query.takeIf { destination == Destination.MessageSearch })
            } catch (error: kotlinx.coroutines.CancellationException) {
                throw error
            } catch (error: Exception) {
                readError = error.message ?: "无法读取对话"
            } finally {
                reading = false
            }
        }
    }
    Page(destination, navigation::back, actions = {
        if (destination == Destination.History) IconButton(onClick = { navigation.open(Destination.MessageSearch) }) {
            Icon(HugeIcons.Search01, "搜索消息")
        }
    }) {
        val results = state.conversations.sortedByDescending { it.pinned }.mapNotNull { conversation ->
            val messages = matches[conversation.id].orEmpty()
            if (destination == Destination.History || messages.isNotEmpty()) conversation to messages else null
        }
        Column(Modifier.fillMaxSize()) {
            if (destination == Destination.MessageSearch) {
                OutlinedTextField(query, { query = it }, Modifier.fillMaxWidth().padding(16.dp),
                    placeholder = { Text("搜索对话中的消息") }, singleLine = true,
                    leadingIcon = { Icon(HugeIcons.Search01, null) })
            }
            if (reading && results.isEmpty()) {
                Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                    androidx.compose.material3.CircularProgressIndicator()
                }
            } else if (readError != null) {
                EmptyPage(readError.orEmpty())
            } else if (results.isEmpty()) {
                EmptyPage(when (destination) {
                    Destination.Favorite -> "暂无收藏消息"
                    Destination.MessageSearch -> if (query.isBlank()) "输入关键词搜索消息" else "没有匹配的消息"
                    else -> "暂无历史对话"
                })
            } else LazyColumn(contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                items(results, key = { it.first.id }) { (conversation, messages) ->
                    CardGroup(title = if (messages.isNotEmpty()) ({ Text(conversation.title) }) else null) {
                        val preview = if (state.hasLoadedMessages(conversation.id)) {
                            conversation.messages.lastOrNull()?.summaryAsText(72)
                        } else conversation.preview
                        if (destination == Destination.History) link(conversation.title, preview) {
                            navigation.chat(conversation.id)
                        }
                        messages.forEach { message -> link(message) { navigation.chat(conversation.id) } }
                    }
                }
            }
        }
    }
}

@Composable
internal fun SharePage(state: FrontendState, navigation: Navigation, shared: String, onHandled: () -> Unit) {
    val uiScope = rememberCoroutineScope()
    var saving by remember { mutableStateOf(false) }
    val itemId = navigation.current.itemId
    val conversationId by navigation.conversationId.collectAsState()
    val text = shared.ifBlank { state.conversation(conversationId).messages.firstOrNull { it.id == itemId }?.toText().orEmpty() }
    Page(Destination.ShareHandler, { onHandled(); navigation.back() }) {
        PageColumn {
            if (text.isNotBlank()) HeadingCard("共享内容", text)
            CardGroup(title = { Text("发送到助手") }) {
                state.assistants.forEach { assistant ->
                    link(assistant.name) {
                        if (!saving) {
                            saving = true
                            state.selectAssistant(assistant)
                            val conversation = Conversation(title = text.take(36))
                            val save = if (text.isNotBlank()) state.saveMessage(conversation, UIMessage.user(text)) else null
                            uiScope.launch {
                                if (save == null || save.await() != null) {
                                    onHandled()
                                    navigation.chat(conversation.id)
                                }
                                saving = false
                            }
                        }
                    }
                }
            }
        }
    }
}
