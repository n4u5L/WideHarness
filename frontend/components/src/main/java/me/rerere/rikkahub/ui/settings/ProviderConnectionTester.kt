// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/pages/setting/components/ProviderConnectionTester.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

import me.rerere.ai.provider.ModelProvider
import me.rerere.ai.provider.Model
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.CancellationException
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.LinearWavyProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.SheetValue
import androidx.compose.material3.rememberBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import me.rerere.ai.provider.ModelType
import me.rerere.ai.provider.ProviderSetting
import me.rerere.rikkahub.R
import me.rerere.rikkahub.ui.components.ai.ModelSelector
import me.rerere.rikkahub.ui.theme.extendColors
import me.rerere.rikkahub.utils.UiState

// 只有 dialog 本身，开关由调用方持有：入口按钮所在的悬浮工具栏会在键盘弹出时移出 composition，
// 如果 dialog 挂在按钮下面，点模型搜索框弹出键盘就会把 dialog 连同 sheet 一起销毁
interface ProviderConnectionProbe {
    suspend fun complete(provider: ProviderSetting, model: Model): String
    fun stream(provider: ProviderSetting, model: Model): Flow<String>
    suspend fun checkToolCall(provider: ProviderSetting, model: Model): String
}

@Composable
fun ProviderConnectionTestDialog(
    internalProvider: ProviderSetting,
    probe: ProviderConnectionProbe,
    onDismissRequest: () -> Unit,
) {
    val scope = rememberCoroutineScope()

    var model by remember(internalProvider) {
        mutableStateOf(internalProvider.models.firstOrNull { it.type == ModelType.CHAT })
    }
    var nonStreamingState: UiState<String> by remember { mutableStateOf(UiState.Idle) }
    var streamingState: UiState<String> by remember { mutableStateOf(UiState.Idle) }
    var toolsState: UiState<String> by remember { mutableStateOf(UiState.Idle) }
    var streamingText by remember { mutableStateOf("") }
    val running = nonStreamingState == UiState.Loading || streamingState == UiState.Loading || toolsState == UiState.Loading

    fun resetStates() {
        nonStreamingState = UiState.Idle
        streamingState = UiState.Idle
        toolsState = UiState.Idle
        streamingText = ""
    }

    AlertDialog(
        onDismissRequest = onDismissRequest,
        title = {
            Text(stringResource(R.string.setting_provider_page_test_connection))
        },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                ModelSelector(
                    modelId = model?.id,
                    providers = listOf(ModelProvider(
                        internalProvider.id.toString(),
                        internalProvider.name,
                        internalProvider.models,
                    )),
                    type = ModelType.CHAT,
                    modifier = Modifier.fillMaxWidth()
                ) {
                    model = it
                }

                TestResultItem(
                    label = stringResource(R.string.setting_provider_page_test_non_streaming),
                    state = nonStreamingState,
                    resultText = (nonStreamingState as? UiState.Success)?.data ?: ""
                )

                TestResultItem(
                    label = stringResource(R.string.setting_provider_page_test_streaming),
                    state = streamingState,
                    resultText = streamingText
                )

                TestResultItem(
                    label = stringResource(R.string.setting_provider_page_test_tool_call),
                    state = toolsState,
                    resultText = (toolsState as? UiState.Success)?.data ?: ""
                )
            }
        },
        dismissButton = {
            TextButton(onClick = onDismissRequest) {
                Text(stringResource(R.string.cancel))
            }
        },
        confirmButton = {
            TextButton(
                onClick = {
                    val selected = model ?: return@TextButton
                    resetStates()
                    nonStreamingState = UiState.Loading
                    streamingState = UiState.Loading
                    toolsState = UiState.Loading
                    scope.launch {
                        launch {
                            nonStreamingState = probeResult { probe.complete(internalProvider, selected) }
                        }
                        launch {
                            streamingState = probeResult {
                                probe.stream(internalProvider, selected).collect { streamingText += it }
                                streamingText
                            }
                        }
                        launch {
                            toolsState = probeResult { probe.checkToolCall(internalProvider, selected) }
                        }
                    }
                },
                enabled = model != null && !running,
            ) {
                Text(stringResource(R.string.setting_provider_page_test))
            }
        }
    )
}

private suspend fun probeResult(probe: suspend () -> String): UiState<String> = try {
    UiState.Success(probe())
} catch (error: CancellationException) {
    throw error
} catch (error: Exception) {
    UiState.Error(error)
}

@Composable
private fun TestResultItem(
    label: String,
    state: UiState<String>,
    resultText: String
) {
    var showErrorSheet by remember { mutableStateOf(false) }

    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.Top,
        horizontalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        Text(
            text = label,
            style = MaterialTheme.typography.bodyMedium,
            modifier = Modifier.width(120.dp),
            maxLines = 2,
            overflow = TextOverflow.Ellipsis
        )
        when (state) {
            is UiState.Idle -> Text(
                text = "—",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            is UiState.Loading -> LinearWavyProgressIndicator(modifier = Modifier.weight(1f))
            is UiState.Success -> Column(
                modifier = Modifier.weight(1f),
                verticalArrangement = Arrangement.spacedBy(2.dp)
            ) {
                Text(
                    text = "✓",
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.extendColors.green6
                )
                if (resultText.isNotBlank()) {
                    Text(
                        text = resultText,
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        maxLines = 3,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }
            is UiState.Error -> Text(
                text = state.error.message ?: "Error",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.extendColors.red6,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier
                    .weight(1f)
                    .clickable { showErrorSheet = true }
            )
        }
    }

    if (showErrorSheet && state is UiState.Error) {
        val sheetState = rememberBottomSheetState(initialValue = SheetValue.Hidden, enabledValues = setOf(SheetValue.Hidden, SheetValue.Expanded))
        val stackTrace = remember(state.error) {
            state.error.stackTraceToString()
        }
        ModalBottomSheet(
            onDismissRequest = { showErrorSheet = false },
            sheetState = sheetState,
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .fillMaxHeight(0.8f)
                    .padding(16.dp)
                    .verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Text(
                    text = label,
                    style = MaterialTheme.typography.titleMedium
                )
                Text(
                    text = state.error.message ?: "Error",
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.extendColors.red6
                )
                Text(
                    text = stackTrace,
                    style = MaterialTheme.typography.bodySmall.copy(fontFamily = FontFamily.Monospace),
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
        }
    }
}
