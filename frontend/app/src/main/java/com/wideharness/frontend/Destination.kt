package com.wideharness.frontend

import androidx.compose.runtime.Composable
import androidx.compose.ui.res.stringResource
import me.rerere.rikkahub.R as ComponentResources

internal enum class Destination(val title: String, val titleResource: Int = 0, val largeTitle: Boolean = true) {
    Chat("新对话", R.string.chat_page_new_chat, false),
    ShareHandler("分享至助手", largeTitle = false),
    History("历史记录", R.string.history_page_title, false),
    Favorite("收藏", R.string.favorite_page_title),
    Assistant("助手", ComponentResources.string.assistant_page_title),
    AssistantDetail("助手详情", largeTitle = false),
    AssistantBasic("基本设置", R.string.assistant_page_tab_basic),
    AssistantPrompt("提示词", R.string.assistant_page_tab_prompt),
    AssistantMemory("记忆", R.string.assistant_page_tab_memory),
    MemoryFile("记忆文件"),
    AssistantRequest("请求参数", R.string.assistant_page_tab_request),
    AssistantLocalTool("本地工具", R.string.assistant_page_tab_local_tools),
    AssistantInjections("助手扩展"),
    Setting("设置", R.string.settings),
    SettingTheme("主题"),
    SettingPreferences("偏好设置"),
    SettingPreferencesTheme("主题与配色"),
    SettingPreferencesNotification("通知"),
    SettingPreferencesGeneral("通用"),
    SettingPreferencesUI("界面"),
    SettingProvider("模型供应商"),
    SettingProviderDetail("供应商详情", largeTitle = false),
    SettingModels("模型与提示词"),
    SettingAbout("关于", largeTitle = false),
    QuickStart("快速开始"),
    Debug("调试", largeTitle = false),
    Extensions("扩展"),
    QuickMessages("快捷消息"),
    Prompts("提示词注入"),
    Skills("技能"),
    Workspaces("工作区"),
    WorkspaceDetail("工作区详情", largeTitle = false),
    SkillDetail("技能详情"),
    MessageSearch("搜索消息"),
}

@Composable
internal fun Destination.label(): String = if (titleResource != 0) stringResource(titleResource) else title

internal data class Screen(val destination: Destination, val itemId: String? = null)
