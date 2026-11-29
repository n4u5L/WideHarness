package com.wideharness.frontend

import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import kotlin.uuid.Uuid
import me.rerere.rikkahub.ui.components.ui.CardGroup

@Composable
internal fun ExtensionPage(state: FrontendState, navigation: Navigation, screen: Screen) {
    val destination = screen.destination
    if (destination == Destination.QuickMessages || destination == Destination.Skills) {
        CollectionPage(state, navigation, destination)
        return
    }
    val itemId = screen.itemId.orEmpty()
    val itemKey = "item/$itemId"
    Page(destination, navigation::back) {
        when (destination) {
            Destination.Extensions -> PageColumn {
                RouteGroup("扩展", navigation,
                    Destination.QuickMessages to "保存可以快速插入的常用消息",
                    Destination.Prompts to "管理模式和知识书",
                    Destination.Skills to "为助手配置可用技能",
                    Destination.Workspaces to "按项目组织对话",
                )
            }
            Destination.Prompts -> Tabs(listOf("模式注入", "知识书")) { tab -> PromptCollection(state, tab) }
            Destination.SkillDetail -> PageColumn {
                CardGroup {
                    field(state, "$itemKey/name", "技能名称")
                    field(state, "$itemKey/description", "描述")
                    field(state, "$itemKey/content", "SKILL.md", multiline = true)
                }
            }
            else -> error("Unexpected extension destination: $destination")
        }
    }
}

@Composable
private fun CollectionPage(state: FrontendState, navigation: Navigation, destination: Destination) {
    val ids = state.collection(destination)
    var creating by remember { mutableStateOf(false) }
    var editing by remember { mutableStateOf<String?>(null) }
    Page(destination, navigation::back, floatingActionButton = { AddButton("新建${destination.title}") { creating = true } }) {
        if (ids.isEmpty()) EmptyPage("${destination.title}为空", actionLabel = "新建") { creating = true }
        else PageColumn {
            CardGroup {
                ids.forEach { id ->
                    val key = "item/$id"
                    link(state.fieldValue("$key/name") ?: id, state.fieldValue("$key/content")?.take(80)) {
                        when (destination) {
                            Destination.QuickMessages -> editing = id
                            Destination.Skills -> navigation.open(Destination.SkillDetail, id)
                            else -> Unit
                        }
                    }
                }
            }
        }
    }
    if (creating) EntryDialog("新建${destination.title}", "名称", close = { creating = false }) { name ->
        val id = Uuid.random().toString()
        state.saveCollection(destination, ids + id, "item/$id/name" to name)
        when (destination) {
            Destination.QuickMessages -> editing = id
            Destination.Skills -> navigation.open(Destination.SkillDetail, id)
            else -> Unit
        }
    }
    val id = editing
    if (id != null) EditContent(state, id, "编辑快捷消息", { editing = null }) {
        state.saveCollection(destination, ids - id)
    }
}

@Composable
private fun PromptCollection(state: FrontendState, tab: Int) {
    val category = if (tab == 0) "模式" else "知识书"
    val bucket = "prompts/$tab"
    val ids = state.fieldValue(bucket).orEmpty().split('|').filter(String::isNotEmpty)
    var adding by remember(tab) { mutableStateOf(false) }
    var editing by remember(tab) { mutableStateOf<String?>(null) }
    if (ids.isEmpty()) EmptyPage("暂无$category", actionLabel = "添加$category") { adding = true }
    else PageColumn {
        CardGroup {
            ids.forEach { id -> link(state.fieldValue("item/$id/name") ?: id) { editing = id } }
            item(onClick = { adding = true }) { Text("添加$category") }
        }
    }
    if (adding) EntryDialog("添加$category", "名称", close = { adding = false }) { name ->
        val id = Uuid.random().toString()
        state.saveCollection(
            Destination.Prompts,
            state.collection(Destination.Prompts) + id,
            "item/$id/name" to name,
            bucket to (ids + id).joinToString("|"),
        )
        editing = id
    }
    val id = editing
    if (id != null) EditContent(state, id, "编辑$category", { editing = null }) {
        state.saveCollection(
            Destination.Prompts,
            state.collection(Destination.Prompts) - id,
            bucket to (ids - id).joinToString("|"),
        )
    }
}

@Composable
private fun EditContent(state: FrontendState, id: String, title: String, close: () -> Unit, delete: () -> Unit) {
    val key = "item/$id"
    androidx.compose.material3.ModalBottomSheet(onDismissRequest = close) {
        CardGroup(Modifier.fillMaxWidth(), title = { Text(title) }) {
            field(state, "$key/name", "标题")
            field(state, "$key/content", "内容", multiline = true)
            item(onClick = { delete(); close() }) { Text("删除") }
            item(onClick = close) { Text("完成") }
        }
    }
}

