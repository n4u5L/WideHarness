package com.wideharness.frontend

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.ListItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.SheetValue
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import kotlin.uuid.Uuid
import kotlinx.coroutines.launch
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Codesandbox
import me.rerere.hugeicons.stroke.MoreVertical
import me.rerere.rikkahub.ui.components.ui.CardGroup

@Composable
internal fun WorkspaceListPage(state: FrontendState, navigation: Navigation) {
    val uiScope = rememberCoroutineScope()
    var creating by remember { mutableStateOf(false) }
    val counts = state.conversations.groupingBy { it.workspaceId }.eachCount()

    Page(
        Destination.Workspaces,
        navigation::back,
        floatingActionButton = { AddButton("新建工作区") { creating = true } },
    ) {
        if (state.workspaces.isEmpty()) {
            EmptyPage("暂无工作区", "创建工作区，按项目组织对话。")
        } else {
            LazyColumn(
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(start = 16.dp, top = 8.dp, end = 16.dp, bottom = 88.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(state.workspaces, key = { it.id }) { workspace ->
                    CardGroup {
                        link(workspace.name, "${counts[workspace.id] ?: 0} 个对话", HugeIcons.Codesandbox) {
                            navigation.open(Destination.WorkspaceDetail, workspace.id)
                        }
                    }
                }
            }
        }
    }
    if (creating) EntryDialog("新建工作区", "工作区名称", close = { creating = false }) { name ->
        val save = state.saveWorkspace(null, name)
        uiScope.launch {
            val id = save.await()
            if (id != null && navigation.current.destination == Destination.Workspaces) navigation.open(Destination.WorkspaceDetail, id)
        }
    }
}

@Composable
internal fun WorkspaceDetailPage(state: FrontendState, navigation: Navigation, id: String) {
    val uiScope = rememberCoroutineScope()
    val workspace = state.workspaces.firstOrNull { it.id == id }
    if (workspace == null) {
        Page(Destination.WorkspaceDetail, navigation::back) { EmptyPage("工作区不存在") }
        return
    }
    val conversations = state.conversations.filter { it.workspaceId == id }.sortedByDescending { it.pinned }
    val otherConversations = state.conversations.filter { it.workspaceId != id }
    val newChat = Destination.Chat.label()
    val startChat = { navigation.chat(Uuid.random().toString(), workspace.id) }
    var menu by remember { mutableStateOf(false) }
    var renaming by remember { mutableStateOf(false) }
    var deleting by remember { mutableStateOf(false) }
    var importing by remember { mutableStateOf(false) }

    Page(
        Destination.WorkspaceDetail,
        navigation::back,
        title = workspace.name,
        actions = {
            Box {
                IconButton(onClick = { menu = true }) { Icon(HugeIcons.MoreVertical, "工作区菜单") }
                DropdownMenu(menu, { menu = false }) {
                    DropdownMenuItem({ Text("重命名") }, { menu = false; renaming = true })
                    DropdownMenuItem(
                        text = { Text("移入已有对话") },
                        onClick = { menu = false; importing = true },
                        enabled = otherConversations.isNotEmpty(),
                    )
                    DropdownMenuItem({ Text("删除工作区") }, { menu = false; deleting = true })
                }
            }
        },
        floatingActionButton = { AddButton("在工作区中新建对话", startChat) },
    ) {
        if (conversations.isEmpty()) {
            EmptyPage("暂无对话", actionLabel = newChat, action = startChat)
        } else {
            LazyColumn(
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(start = 16.dp, top = 8.dp, end = 16.dp, bottom = 88.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                items(conversations, key = { it.id }) { conversation ->
                    val preview = if (state.hasLoadedMessages(conversation.id)) {
                        conversation.messages.lastOrNull()?.summaryAsText(72)
                    } else conversation.preview
                    CardGroup {
                        link(conversation.title.ifBlank { newChat }, preview) { navigation.chat(conversation.id) }
                    }
                }
            }
        }
    }

    if (renaming) EntryDialog("重命名工作区", "工作区名称", workspace.name, { renaming = false }) { name ->
        state.saveWorkspace(workspace.id, name)
    }
    if (deleting) AlertDialog(
        onDismissRequest = { deleting = false },
        title = { Text("删除工作区") },
        text = { Text("删除「${workspace.name}」后，里面的对话会移到未分组。") },
        confirmButton = {
            TextButton(onClick = {
                deleting = false
                val deletion = state.deleteWorkspace(workspace.id)
                uiScope.launch {
                    if (deletion.await() != null && navigation.current == Screen(Destination.WorkspaceDetail, id)) navigation.back()
                }
            }) { Text("删除") }
        },
        dismissButton = { TextButton(onClick = { deleting = false }) { Text("取消") } },
    )
    if (importing) ModalBottomSheet(
        onDismissRequest = { importing = false },
        sheetState = rememberBottomSheetState(
            initialValue = SheetValue.Hidden,
            enabledValues = setOf(SheetValue.Hidden, SheetValue.Expanded),
        ),
    ) {
        Column(Modifier.padding(bottom = 16.dp)) {
            Text("移入已有对话", Modifier.padding(horizontal = 16.dp), style = MaterialTheme.typography.titleLarge)
            LazyColumn(Modifier.heightIn(max = 360.dp)) {
                items(otherConversations, key = { it.id }) { conversation ->
                    val source = state.workspaces.firstOrNull { it.id == conversation.workspaceId }?.name ?: "未分组"
                    ListItem(
                        headlineContent = {
                            Text(conversation.title.ifBlank { newChat }, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        },
                        supportingContent = { Text(source) },
                        modifier = Modifier.clickable {
                            importing = false
                            state.moveConversation(conversation.id, workspace.id)
                        },
                    )
                }
            }
        }
    }
}
