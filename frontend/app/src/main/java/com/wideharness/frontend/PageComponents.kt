package com.wideharness.frontend

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.FloatingActionButton
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.unit.dp
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Add01
import me.rerere.hugeicons.stroke.ArrowRight01
import me.rerere.hugeicons.stroke.LeftToRightListBullet
import me.rerere.rikkahub.ui.components.ai.ExtensionEmptyState
import me.rerere.rikkahub.ui.components.ui.CardGroup
import me.rerere.rikkahub.ui.components.ui.CardGroupIcon
import me.rerere.rikkahub.ui.components.ui.CardGroupScope
import me.rerere.rikkahub.ui.components.ui.PagerTab
import me.rerere.rikkahub.ui.components.ui.PagerTabs
import me.rerere.rikkahub.ui.components.ui.switchItem

@Composable
internal fun PageColumn(content: @Composable ColumnScope.() -> Unit) {
    Column(
        modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp, vertical = 8.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
        content = content,
    )
}

internal fun CardGroupScope.link(label: String, summary: String? = null, icon: ImageVector? = null, action: () -> Unit) {
    item(
        onClick = action,
        supportingContent = summary?.let { description -> @Composable { Text(description) } },
        leadingContent = icon?.let { glyph -> @Composable { CardGroupIcon(glyph) } },
        trailingContent = { Icon(HugeIcons.ArrowRight01, null) },
    ) { Text(label) }
}

internal fun CardGroupScope.field(
    state: FrontendState,
    key: String,
    label: String,
    default: String = "",
    multiline: Boolean = false,
) {
    formItem(headlineContent = { Text(label) }) {
        OutlinedTextField(
            value = state.fieldValue(key) ?: default,
            onValueChange = { state.setField(key, it) },
            modifier = Modifier.fillMaxWidth(),
            singleLine = !multiline,
            minLines = if (multiline) 4 else 1,
        )
    }
}

internal fun CardGroupScope.toggle(state: FrontendState, key: String, label: String, default: Boolean = false) {
    switchItem(
        checked = state.fieldValue(key)?.toBoolean() ?: default,
        onCheckedChange = { state.setField(key, it.toString()) },
    ) { Text(label) }
}

@Composable
internal fun EmptyPage(message: String, description: String? = null, actionLabel: String? = null, action: (() -> Unit)? = null) {
    Box(Modifier.fillMaxSize().padding(16.dp), contentAlignment = Alignment.Center) {
        ExtensionEmptyState(message, description, actionLabel, action)
    }
}

@Composable
internal fun AddButton(label: String, onClick: () -> Unit) {
    FloatingActionButton(onClick = onClick) { Icon(HugeIcons.Add01, label) }
}

@Composable
internal fun EntryDialog(title: String, label: String, initial: String = "", close: () -> Unit, save: (String) -> Unit) {
    var value by remember { mutableStateOf(initial) }
    AlertDialog(
        onDismissRequest = close,
        title = { Text(title) },
        text = {
            OutlinedTextField(value, { value = it }, modifier = Modifier.fillMaxWidth(), label = { Text(label) }, singleLine = true)
        },
        confirmButton = {
            TextButton(onClick = { save(value.trim()); close() }, enabled = value.isNotBlank()) { Text("保存") }
        },
        dismissButton = { TextButton(onClick = close) { Text("取消") } },
    )
}

@Composable
internal fun Tabs(labels: List<String>, content: @Composable (Int) -> Unit) {
    val pager = rememberPagerState { labels.size }
    val tabs = remember(labels) {
        labels.map { title ->
            object : PagerTab {
                override val icon = HugeIcons.LeftToRightListBullet
                override val label: String
                    @Composable get() = title
            }
        }
    }
    Column(Modifier.fillMaxSize()) {
        PagerTabs(pager, tabs, modifier = Modifier.padding(vertical = 4.dp), contentPadding = PaddingValues(horizontal = 16.dp))
        HorizontalPager(pager, modifier = Modifier.fillMaxWidth().weight(1f)) { index -> content(index) }
    }
}

@Composable
internal fun HeadingCard(title: String, description: String) {
    androidx.compose.material3.Surface(
        modifier = Modifier.fillMaxWidth(),
        color = MaterialTheme.colorScheme.primaryContainer,
        shape = MaterialTheme.shapes.extraLarge,
    ) {
        Column(Modifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(title, style = MaterialTheme.typography.titleLargeEmphasized)
            Text(description, style = MaterialTheme.typography.bodyMedium)
        }
    }
}

@Composable
internal fun RouteGroup(title: String, navigation: Navigation, vararg routes: Pair<Destination, String>) {
    val labels = routes.map { it.first.label() }
    CardGroup(title = { Text(title) }) {
        routes.forEachIndexed { index, (destination, description) ->
            link(labels[index], description) { navigation.open(destination) }
        }
    }
}
