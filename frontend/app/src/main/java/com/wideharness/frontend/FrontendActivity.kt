package com.wideharness.frontend

import android.app.Activity
import android.app.Application
import android.content.Context
import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LargeFlexibleTopAppBar
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.unit.dp
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.SavedStateHandle
import java.io.IOException
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlin.uuid.Uuid
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.ArrowLeft01
import me.rerere.rikkahub.ui.context.ComponentEnvironment
import me.rerere.rikkahub.ui.context.LocalToaster
import me.rerere.rikkahub.ui.theme.WideHarnessTheme

interface FrontendHost {
    fun openTerminal(activity: Activity)

    @Throws(IOException::class)
    fun startBackend(reinstallDependencies: Boolean): Process
}

class FrontendActivity : ComponentActivity() {
    private var sharedText by mutableStateOf<String?>(null)
    private val frontendModel by viewModels<FrontendViewModel>()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        acceptShare(intent)
        val host = application as FrontendHost
        setContent {
            val runtime = frontendModel.runtime
            Frontend(runtime.state, runtime.attachments, frontendModel.navigation, runtime.startup, runtime::prepareBackend, sharedText,
                { host.openTerminal(this) }) { sharedText = null }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        acceptShare(intent)
    }

    private fun acceptShare(intent: Intent) {
        if (intent.action == Intent.ACTION_SEND) sharedText = intent.getStringExtra(Intent.EXTRA_TEXT)
    }
}

internal sealed interface BackendStartup {
    data class Preparing(val reinstalling: Boolean = false) : BackendStartup
    data object Ready : BackendStartup
    data class Failed(val message: String, val canReinstallDependencies: Boolean) : BackendStartup
}

internal class FrontendViewModel(application: Application, savedState: SavedStateHandle) : AndroidViewModel(application) {
    val runtime = FrontendRuntime.get(application).also { it.ensurePrepared() }
    val navigation = Navigation(savedState, runtime.state)
}

internal class FrontendRuntime private constructor(application: Application) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val backend = BackendClient((application as FrontendHost)::startBackend, scope)
    val generation = ChatGeneration(application)
    val attachments = ChatAttachments(application)
    private val settingsStore = FrontendSettingsStore.get(application)
    val state = FrontendState(
        scope, backend, generation, settingsStore,
        application.getSharedPreferences("rikkahub.preferences", Context.MODE_PRIVATE),
    )
    var startup by mutableStateOf<BackendStartup>(BackendStartup.Preparing())
        private set
    private var preparation: Job? = null

    fun ensurePrepared() {
        if (preparation == null) prepareBackend()
    }

    fun prepareBackend(reinstallDependencies: Boolean = false) {
        if (startup == BackendStartup.Ready || preparation?.isActive == true) return
        startup = BackendStartup.Preparing(reinstallDependencies)
        preparation = scope.launch {
            try {
                settingsStore.awaitLoaded()
                state.loadConversationIndex(reinstallDependencies)
                startup = BackendStartup.Ready
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                startup = BackendStartup.Failed(
                    error.message ?: "无法启动聊天后端",
                    (error as? BackendStartupException)?.canReinstallDependencies == true,
                )
            }
        }
    }

    companion object {
        private var instance: FrontendRuntime? = null

        fun get(application: Application): FrontendRuntime =
            instance ?: FrontendRuntime(application).also { instance = it }
    }
}

internal class Navigation(private val savedState: SavedStateHandle, private val state: FrontendState) {
    private var stack by mutableStateOf(listOf(Screen(Destination.Chat)))
    val current: Screen get() = stack.last()
    val canGoBack: Boolean get() = stack.size > 1
    val conversationId = savedState.getMutableStateFlow("conversation", Uuid.random().toString())

    init {
        savedState.get<String>("workspace")?.let { state.chatUiState(conversationId.value).draftWorkspaceId = it }
    }

    fun open(destination: Destination, itemId: String? = null) {
        val screen = Screen(destination, itemId)
        if (screen != current) stack = stack + screen
    }

    fun back() {
        if (canGoBack) stack = stack.dropLast(1)
    }

    fun chat(id: String, workspaceId: String? = null) {
        val chat = state.chatUiState(id)
        if (workspaceId != null) chat.draftWorkspaceId = workspaceId
        savedState["workspace"] = chat.draftWorkspaceId
        conversationId.value = id
        stack = listOf(Screen(Destination.Chat))
    }

    fun setDraftWorkspace(workspaceId: String?) {
        state.chatUiState(conversationId.value).draftWorkspaceId = workspaceId
        savedState["workspace"] = workspaceId
    }
}

@Composable
private fun Frontend(
    state: FrontendState,
    attachments: ChatAttachments,
    navigation: Navigation,
    startup: BackendStartup,
    retryStartup: (Boolean) -> Unit,
    sharedText: String?,
    onOpenTerminal: () -> Unit,
    onShareHandled: () -> Unit,
) {
    androidx.compose.runtime.LaunchedEffect(sharedText) {
        if (sharedText != null) navigation.open(Destination.ShareHandler)
    }
    BackHandler(navigation.canGoBack) {
        if (navigation.current.destination == Destination.ShareHandler) onShareHandled()
        navigation.back()
    }
    WideHarnessTheme(state.colorMode, state.amoled, state.theme.dynamicColor, state.theme.themeId, state.theme.customThemes) {
        Surface(Modifier.fillMaxSize()) {
            if (startup != BackendStartup.Ready) {
                BackendStartupPage(startup, retryStartup)
                return@Surface
            }
            ComponentEnvironment(displaySettings = state.display, attachments = attachments) {
                val toaster = LocalToaster.current
                androidx.compose.runtime.LaunchedEffect(state.workspaceError) {
                    state.workspaceError?.let { message ->
                        toaster.show(message)
                        state.clearWorkspaceError()
                    }
                }
                val screen = navigation.current
                androidx.compose.runtime.key(screen) {
                    when (screen.destination) {
                        Destination.Chat -> ChatPage(state, navigation)
                        Destination.ShareHandler -> SharePage(state, navigation, sharedText.orEmpty(), onShareHandled)
                        Destination.History, Destination.Favorite, Destination.MessageSearch -> ConversationPage(state, navigation, screen.destination)
                        Destination.Assistant, Destination.AssistantDetail, Destination.AssistantBasic, Destination.AssistantPrompt,
                        Destination.AssistantMemory, Destination.MemoryFile, Destination.AssistantRequest,
                        Destination.AssistantLocalTool, Destination.AssistantInjections -> AssistantPage(state, navigation, screen)
                        Destination.Setting, Destination.SettingTheme, Destination.SettingPreferences,
                        Destination.SettingPreferencesTheme, Destination.SettingPreferencesNotification, Destination.SettingPreferencesGeneral,
                        Destination.SettingPreferencesUI, Destination.SettingProvider,
                        Destination.SettingProviderDetail, Destination.SettingModels, Destination.SettingAbout,
                        Destination.QuickStart, Destination.Debug -> SettingsPage(state, navigation, screen, onOpenTerminal)
                        Destination.Workspaces -> WorkspaceListPage(state, navigation)
                        Destination.WorkspaceDetail -> WorkspaceDetailPage(state, navigation, screen.itemId.orEmpty())
                        Destination.Extensions, Destination.QuickMessages, Destination.Prompts, Destination.Skills,
                        Destination.SkillDetail -> ExtensionPage(state, navigation, screen)
                    }
                }
            }
        }
    }
}

@Composable
private fun BackendStartupPage(startup: BackendStartup, retry: (Boolean) -> Unit) {
    Box(Modifier.fillMaxSize().padding(24.dp), contentAlignment = Alignment.Center) {
        Column(verticalArrangement = Arrangement.spacedBy(12.dp),
            horizontalAlignment = Alignment.CenterHorizontally) {
            when (startup) {
                is BackendStartup.Preparing -> {
                    CircularProgressIndicator()
                    Text(if (startup.reinstalling) "正在重新安装后端依赖" else "正在启动聊天后端")
                }
                is BackendStartup.Failed -> {
                    Text("聊天后端准备失败")
                    Text(startup.message, Modifier.weight(1f, fill = false).verticalScroll(rememberScrollState()))
                    Button(onClick = { retry(false) }) { Text("重试启动") }
                    if (startup.canReinstallDependencies) {
                        TextButton(onClick = { retry(true) }) { Text("重新安装依赖") }
                    }
                }
                BackendStartup.Ready -> Unit
            }
        }
    }
}

@Composable
internal fun Page(
    destination: Destination,
    back: () -> Unit,
    title: String = destination.label(),
    actions: @Composable androidx.compose.foundation.layout.RowScope.() -> Unit = {},
    floatingActionButton: @Composable () -> Unit = {},
    content: @Composable () -> Unit,
) {
    val scroll = TopAppBarDefaults.exitUntilCollapsedScrollBehavior()
    Scaffold(
        modifier = if (destination.largeTitle) Modifier.nestedScroll(scroll.nestedScrollConnection) else Modifier,
        topBar = {
            val navigationIcon: @Composable () -> Unit = {
                IconButton(onClick = back) { Icon(HugeIcons.ArrowLeft01, "返回") }
            }
            if (destination.largeTitle) {
                LargeFlexibleTopAppBar(title = { Text(title) }, navigationIcon = navigationIcon, actions = actions, scrollBehavior = scroll)
            } else {
                TopAppBar(title = { Text(title) }, navigationIcon = navigationIcon, actions = actions)
            }
        },
        floatingActionButton = floatingActionButton,
    ) { padding ->
        Box(Modifier.fillMaxSize().padding(padding)) { content() }
    }
}
