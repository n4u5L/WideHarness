// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/pages/setting/SettingPreferencesNetworkPage.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

import kotlinx.coroutines.CancellationException
import me.rerere.rikkahub.data.datastore.NetworkSetting
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.FilledTonalButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LoadingIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalResources
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import me.rerere.ui.toast.ToastType
import kotlinx.coroutines.launch
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.ArrowRight01
import me.rerere.hugeicons.stroke.View
import me.rerere.hugeicons.stroke.ViewOff
import me.rerere.rikkahub.R
import me.rerere.rikkahub.data.remote.toProxyOrNull
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.components.ui.switchItem
import me.rerere.rikkahub.ui.context.LocalToaster

@Composable
fun NetworkSettings(
    network: NetworkSetting,
    defaultUserAgent: String,
    onNetworkChange: ((NetworkSetting) -> NetworkSetting) -> Unit,
    onTestProxy: suspend (NetworkSetting) -> Unit,
    modifier: Modifier = Modifier,
    contentPadding: PaddingValues = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
) {
    var userAgent by remember(network.userAgent) {
        mutableStateOf(network.userAgent)
    }
    var proxyUrl by remember(network.proxyUrl) {
        mutableStateOf(network.proxyUrl)
    }
    var proxyUsername by remember(network.proxyUsername) {
        mutableStateOf(network.proxyUsername)
    }
    var proxyPassword by remember(network.proxyPassword) {
        mutableStateOf(network.proxyPassword)
    }
    var proxyUrlDraft by remember { mutableStateOf("") }
    var proxyUsernameDraft by remember { mutableStateOf("") }
    var proxyPasswordDraft by remember { mutableStateOf("") }
    var proxyPasswordVisible by remember { mutableStateOf(false) }
    var proxyDialogVisible by remember { mutableStateOf(false) }
    val proxyUrlInvalid = proxyUrlDraft.isNotBlank() && proxyUrlDraft.toProxyOrNull() == null
    val scope = rememberCoroutineScope()
    val resources = LocalResources.current
    val toaster = LocalToaster.current
    var proxyTesting by remember { mutableStateOf(false) }

    fun updateUserAgent(value: String) {
        userAgent = value
        onNetworkChange { it.copy(userAgent = value) }
    }

    fun saveProxy() {
        onNetworkChange {
            it.copy(
                proxyUrl = proxyUrlDraft.trim(),
                proxyUsername = proxyUsernameDraft,
                proxyPassword = proxyPasswordDraft,
            )
        }
    }

    fun resetProxy() {
        proxyUrlDraft = ""
        proxyUsernameDraft = ""
        proxyPasswordDraft = ""
    }

    fun testProxy() {
        if (proxyUrl.toProxyOrNull() == null || proxyTesting) return
        proxyTesting = true
        scope.launch {
            try {
                onTestProxy(network)
                toaster.show(resources.getString(R.string.backup_page_connection_success), type = ToastType.Success)
            } catch (error: CancellationException) {
                throw error
            } catch (_: Exception) {
                toaster.show(resources.getString(R.string.backup_page_connection_failed, ""), type = ToastType.Error)
            } finally {
                proxyTesting = false
            }
        }
    }

    if (proxyDialogVisible) {
        AlertDialog(
            onDismissRequest = { proxyDialogVisible = false },
            modifier = Modifier.imePadding(),
            title = {
                Text(stringResource(R.string.setting_page_preferences_network_proxy))
            },
            text = {
                Column(
                    modifier = Modifier.verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    OutlinedTextField(
                        value = proxyUrlDraft,
                        onValueChange = { proxyUrlDraft = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = {
                            Text(stringResource(R.string.setting_page_preferences_network_proxy))
                        },
                        placeholder = { Text("http://127.0.0.1:7890") },
                        supportingText = {
                            Text(
                                stringResource(
                                    if (proxyUrlInvalid) {
                                        R.string.setting_page_preferences_network_proxy_invalid
                                    } else {
                                        R.string.setting_page_preferences_network_proxy_desc
                                    }
                                )
                            )
                        },
                        isError = proxyUrlInvalid,
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
                        singleLine = true,
                    )
                    OutlinedTextField(
                        value = proxyUsernameDraft,
                        onValueChange = { proxyUsernameDraft = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text(stringResource(R.string.backup_page_username)) },
                        singleLine = true,
                    )
                    OutlinedTextField(
                        value = proxyPasswordDraft,
                        onValueChange = { proxyPasswordDraft = it },
                        modifier = Modifier.fillMaxWidth(),
                        label = { Text(stringResource(R.string.backup_page_password)) },
                        visualTransformation = if (proxyPasswordVisible) {
                            VisualTransformation.None
                        } else {
                            PasswordVisualTransformation()
                        },
                        trailingIcon = {
                            IconButton(
                                onClick = { proxyPasswordVisible = !proxyPasswordVisible },
                            ) {
                                Icon(
                                    imageVector = if (proxyPasswordVisible) {
                                        HugeIcons.ViewOff
                                    } else {
                                        HugeIcons.View
                                    },
                                    contentDescription = null,
                                )
                            }
                        },
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                        singleLine = true,
                    )
                    TextButton(
                        onClick = ::resetProxy,
                        modifier = Modifier.align(Alignment.End),
                        enabled = proxyUrlDraft.isNotEmpty() ||
                            proxyUsernameDraft.isNotEmpty() ||
                            proxyPasswordDraft.isNotEmpty(),
                    ) {
                        Text(stringResource(R.string.setting_model_page_reset_to_default))
                    }
                }
            },
            confirmButton = {
                TextButton(
                    onClick = {
                        saveProxy()
                        proxyDialogVisible = false
                    },
                    enabled = !proxyUrlInvalid,
                ) {
                    Text(stringResource(R.string.common_confirm))
                }
            },
        )
    }

    LazyColumn(
        modifier = modifier
            .fillMaxSize()
            .imePadding(),
        contentPadding = contentPadding,
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        item {
            CardGroup {
                switchItem(
                    checked = network.enableAutoRetry,
                    onCheckedChange = { enabled ->
                        onNetworkChange { it.copy(enableAutoRetry = enabled) }
                    },
                    supportingContent = {
                        Text(stringResource(R.string.setting_page_preferences_network_auto_retry_desc))
                    },
                    headlineContent = {
                        Text(stringResource(R.string.setting_page_preferences_network_auto_retry))
                    },
                )
            }
        }
        item {
            CardGroup(
                title = {
                    Text(stringResource(R.string.setting_page_preferences_network_user_agent))
                },
            ) {
                formItem {
                    OutlinedTextField(
                        value = userAgent,
                        onValueChange = ::updateUserAgent,
                        modifier = Modifier.fillMaxWidth(),
                        placeholder = { Text(defaultUserAgent) },
                        supportingText = {
                            Text(
                                stringResource(
                                    R.string.setting_page_preferences_network_user_agent_desc,
                                    defaultUserAgent,
                                )
                            )
                        },
                        singleLine = true,
                    )
                    TextButton(
                        onClick = { updateUserAgent("") },
                        modifier = Modifier.align(Alignment.End),
                        enabled = userAgent.isNotEmpty(),
                    ) {
                        Text(stringResource(R.string.setting_model_page_reset_to_default))
                    }
                }
            }
        }
        item {
            CardGroup(
                title = {
                    Text(stringResource(R.string.setting_page_preferences_network_proxy))
                },
            ) {
                item(
                    onClick = {
                        proxyUrlDraft = proxyUrl
                        proxyUsernameDraft = proxyUsername
                        proxyPasswordDraft = proxyPassword
                        proxyPasswordVisible = false
                        proxyDialogVisible = true
                    },
                    headlineContent = {
                        Text(stringResource(R.string.setting_page_config))
                    },
                    supportingContent = {
                        Text(
                            if (proxyUrl.isBlank()) {
                                stringResource(
                                    R.string.setting_page_preferences_network_proxy_desc
                                )
                            } else {
                                proxyUrl
                            }
                        )
                    },
                    trailingContent = {
                        Icon(HugeIcons.ArrowRight01, contentDescription = null)
                    },
                )
                item(
                    headlineContent = {
                        Text(stringResource(R.string.setting_provider_page_test_connection))
                    },
                    trailingContent = {
                        FilledTonalButton(
                            onClick = ::testProxy,
                            enabled = proxyUrl.toProxyOrNull() != null && !proxyTesting,
                        ) {
                            if (proxyTesting) {
                                LoadingIndicator(modifier = Modifier.size(24.dp))
                            } else {
                                Text(stringResource(R.string.setting_provider_page_test))
                            }
                        }
                    },
                )
            }
        }
    }
}
