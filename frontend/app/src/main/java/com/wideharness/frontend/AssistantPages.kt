package com.wideharness.frontend

import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import kotlin.uuid.Uuid
import me.rerere.ai.provider.ModelType
import me.rerere.rikkahub.R as ComponentResources
import me.rerere.rikkahub.ui.components.ai.AssistantPickerItem
import me.rerere.rikkahub.ui.components.ai.ModelSelector
import me.rerere.rikkahub.ui.components.ai.ReasoningButton
import me.rerere.rikkahub.ui.components.ui.CardGroup

@Composable
internal fun AssistantPage(state: FrontendState, navigation: Navigation, screen: Screen) {
    val destination = screen.destination
    val assistant = state.assistants.firstOrNull { it.id == screen.itemId } ?: state.assistant
    val key = "assistant/${assistant.id}"
    if (destination == Destination.Assistant) {
        AssistantList(state, navigation)
        return
    }
    val title = if (destination == Destination.AssistantDetail) assistant.name else destination.label()
    Page(destination, navigation::back, title = title) {
        when (destination) {
            Destination.AssistantDetail -> PageColumn {
                val sections = listOf(
                    Destination.AssistantBasic to "名称、头像及聊天模型",
                    Destination.AssistantPrompt to "系统提示词与消息模板",
                    Destination.AssistantInjections to "快捷消息、模式、知识书与技能",
                    Destination.AssistantMemory to "管理记忆文件和提醒",
                    Destination.AssistantRequest to "自定义请求头与请求体",
                    Destination.AssistantLocalTool to "设备功能和工具权限",
                )
                val labels = sections.map { it.first.label() }
                CardGroup {
                    sections.forEachIndexed { index, (route, summary) ->
                        link(labels[index], summary) { navigation.open(route, assistant.id) }
                    }
                }
            }
            Destination.AssistantBasic -> PageColumn {
                CardGroup {
                    formItem(headlineContent = { Text("名称") }) {
                        OutlinedTextField(assistant.name, { name ->
                            val updated = assistant.copy(name = name)
                            state.saveAssistant(updated)
                        }, Modifier.fillMaxWidth(), singleLine = true)
                    }
                    field(state, "$key/tags", "标签")
                    toggle(state, "$key/avatar", "在对话中显示助手头像")
                    toggle(state, "$key/gradient", "动态渐变聊天背景")
                }
                CardGroup(title = { Text("模型设置") }) {
                    formItem(headlineContent = { Text("聊天模型") }) {
                        val model = state.modelProviders.flatMap { it.models }.firstOrNull {
                            it.id.toString() == state.fieldValue("$key/model")
                        }
                        ModelSelector(model?.id, state.modelProviders, ModelType.CHAT,
                            onSelect = { state.setField("$key/model", it.id.toString()) })
                    }
                    item(
                        headlineContent = { Text(stringResource(ComponentResources.string.assistant_page_thinking_budget)) },
                        trailingContent = {
                            ReasoningButton(
                                reasoningLevel = assistant.reasoningLevel,
                                onUpdateReasoningLevel = { state.saveAssistant(assistant.copy(reasoningLevel = it)) },
                            )
                        },
                    )
                    field(state, "$key/temperature", "温度", "0.7")
                    field(state, "$key/top-p", "Top P", "1.0")
                    field(state, "$key/context-limit", "上下文消息数量", "0")
                }
            }
            Destination.AssistantPrompt -> PageColumn {
                CardGroup {
                    field(state, "$key/prompt", "系统提示词", multiline = true)
                    toggle(state, "$key/conversation-prompt", "允许对话覆盖系统提示词", true)
                }
                CardGroup(title = { Text("消息模板") }) { field(state, "$key/template", "模板", multiline = true) }
            }
            Destination.AssistantMemory -> MemoryPage(state, navigation, assistant.id)
            Destination.MemoryFile -> PageColumn {
                val fileKey = "memory/${screen.itemId}"
                CardGroup {
                    field(state, "$fileKey/path", "文件路径", "MEMORY.md")
                    field(state, "$fileKey/body", "记忆内容", multiline = true)
                }
            }
            Destination.AssistantRequest -> PageColumn {
                CardGroup(title = { Text("自定义请求头") }) { field(state, "$key/headers", "请求头", multiline = true) }
                CardGroup(title = { Text("自定义请求体") }) { field(state, "$key/body", "请求体", "{}", multiline = true) }
            }
            Destination.AssistantLocalTool -> PageColumn {
                CardGroup(title = { Text("本地工具") }) {
                    listOf("读取日历", "写入日历", "屏幕使用时间", "设备控制").forEach { label ->
                        toggle(state, "$key/tools/$label", label)
                    }
                }
            }
            Destination.AssistantInjections -> Tabs(listOf("快捷消息", "模式", "知识书", "技能")) { tab ->
                val target = listOf(Destination.QuickMessages, Destination.Prompts, Destination.Prompts, Destination.Skills)[tab]
                val items = state.collection(target)
                if (items.isEmpty()) EmptyPage("暂无可用项目", actionLabel = "管理${target.title}") { navigation.open(target) }
                else PageColumn {
                    CardGroup { items.forEach { id -> toggle(state, "$key/extensions/$id", state.fieldValue("item/$id/name") ?: id) } }
                }
            }
            else -> error("Unexpected assistant destination: $destination")
        }
    }
}

@Composable
private fun AssistantList(state: FrontendState, navigation: Navigation) {
    var adding by remember { mutableStateOf(false) }
    var query by remember { mutableStateOf("") }
    Page(Destination.Assistant, navigation::back, floatingActionButton = { AddButton("添加助手") { adding = true } }) {
        PageColumn {
            OutlinedTextField(query, { query = it }, Modifier.fillMaxWidth(), singleLine = true, placeholder = { Text("搜索助手") })
            val results = state.assistants.filter { it.name.contains(query, true) }
            if (results.isEmpty()) Text("没有匹配的助手")
            else CardGroup {
                results.forEach { assistant ->
                    link(assistant.name.ifBlank { "未命名助手" }, if (assistant.id == state.assistant.id) "当前助手" else null) {
                        navigation.open(Destination.AssistantDetail, assistant.id)
                    }
                }
            }
        }
    }
    if (adding) EntryDialog("添加助手", "名称", close = { adding = false }) {
        val assistant = AssistantPickerItem(Uuid.random().toString(), it)
        state.saveAssistant(assistant)
        navigation.open(Destination.AssistantDetail, assistant.id)
    }
}

@Composable
private fun MemoryPage(state: FrontendState, navigation: Navigation, assistantId: String) {
    val key = "assistant/$assistantId/memory"
    val files = state.fieldValue("$key/files").orEmpty().split('|').filter(String::isNotEmpty)
    Tabs(listOf("记忆文件", "设置")) { tab ->
        if (tab == 0) PageColumn {
            CardGroup {
                files.forEach { id ->
                    link(state.fieldValue("memory/$id/path") ?: "MEMORY.md") { navigation.open(Destination.MemoryFile, id) }
                }
                item(onClick = {
                    val id = Uuid.random().toString()
                    state.setField("$key/files", (files + id).joinToString("|"))
                    navigation.open(Destination.MemoryFile, id)
                }) { Text("新建记忆文件") }
            }
        } else PageColumn {
            CardGroup {
                toggle(state, "$key/enabled", "启用记忆")
                toggle(state, "$key/reminder", "时间提醒")
                field(state, "$key/interval", "提醒间隔（分钟）", "60")
            }
        }
    }
}
