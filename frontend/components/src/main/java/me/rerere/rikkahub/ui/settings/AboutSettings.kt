// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/pages/setting/SettingAboutPage.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.LocalIndication
import androidx.compose.foundation.clickable
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsPressedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.LayoutCoordinates
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.center
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.toOffset
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Code
import me.rerere.hugeicons.stroke.Earth
import me.rerere.hugeicons.stroke.File02
import me.rerere.hugeicons.stroke.Github
import me.rerere.hugeicons.stroke.SmartPhone01
import me.rerere.rikkahub.R
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.components.ui.CardGroupIcon
import me.rerere.ui.easteregg.EmojiBurstHost

@Composable
fun AboutSettings(
    appName: String,
    version: String,
    modifier: Modifier = Modifier,
    website: String? = null,
    repository: String? = null,
    license: String? = null,
    onOpenDiagnostics: (() -> Unit)? = null,
    logo: (@Composable () -> Unit)? = null,
) {
    val uriHandler = LocalUriHandler.current
    LazyColumn(
        modifier = modifier.fillMaxSize(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        item {
            Column(
                modifier = Modifier.fillMaxWidth(),
                horizontalAlignment = Alignment.CenterHorizontally,
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                logo?.invoke()
                Text(appName, style = MaterialTheme.typography.headlineLargeEmphasized)
            }
        }
        item {
            val containerColor = MaterialTheme.colorScheme.primaryContainer
            val contentColor = MaterialTheme.colorScheme.onPrimaryContainer
            CardGroup {
                item(
                    modifier = Modifier.combinedClickable(
                        onClick = {},
                        onLongClick = onOpenDiagnostics,
                    ),
                    leadingContent = { CardGroupIcon(HugeIcons.Code, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = {
                        Text(version)
                    },
                    headlineContent = { Text(stringResource(R.string.about_page_version)) },
                )
                item(
                    leadingContent = { CardGroupIcon(HugeIcons.SmartPhone01, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = {
                        Text("${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL} / Android ${android.os.Build.VERSION.RELEASE} / SDK ${android.os.Build.VERSION.SDK_INT}")
                    },
                    headlineContent = { Text(stringResource(R.string.about_page_system)) },
                )
            }
        }

        item {
            val containerColor = MaterialTheme.colorScheme.tertiaryContainer
            val contentColor = MaterialTheme.colorScheme.onTertiaryContainer
            CardGroup {
                if (website != null) item(
                    onClick = { uriHandler.openUri(website) },
                    leadingContent = { CardGroupIcon(HugeIcons.Earth, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(website) },
                    headlineContent = { Text(stringResource(R.string.about_page_website)) },
                )
                if (repository != null) item(
                    onClick = { uriHandler.openUri(repository) },
                    leadingContent = { CardGroupIcon(HugeIcons.Github, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(repository) },
                    headlineContent = { Text(stringResource(R.string.about_page_github)) },
                )
                if (license != null) item(
                    onClick = { uriHandler.openUri(license) },
                    leadingContent = { CardGroupIcon(HugeIcons.File02, containerColor = containerColor, contentColor = contentColor) },
                    supportingContent = { Text(license) },
                    headlineContent = { Text(stringResource(R.string.about_page_license)) },
                )
            }
        }
    }
}
