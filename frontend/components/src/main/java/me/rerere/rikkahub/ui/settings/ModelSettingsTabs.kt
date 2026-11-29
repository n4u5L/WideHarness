// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/pages/setting/SettingModelPage.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.settings

import androidx.annotation.StringRes
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.pager.HorizontalPager
import androidx.compose.foundation.pager.rememberPagerState
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import me.rerere.ai.provider.ModelProvider
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.AiBrain01
import me.rerere.hugeicons.stroke.AiEditing
import me.rerere.rikkahub.R
import me.rerere.rikkahub.ui.components.ui.PagerTab
import me.rerere.rikkahub.ui.components.ui.PagerTabs

private enum class ModelSettingTab(
    override val icon: ImageVector,
    @param:StringRes private val labelRes: Int,
) : PagerTab {
    MODEL(HugeIcons.AiBrain01, R.string.setting_model_page_tab_model),
    PROMPT(HugeIcons.AiEditing, R.string.setting_model_page_tab_prompt);

    override val label: String
        @Composable get() = stringResource(labelRes)
}

@Composable
fun ModelSettingsTabs(
    models: DefaultModels,
    prompts: PromptPreferences,
    providers: List<ModelProvider>,
    onModelsChange: ((DefaultModels) -> DefaultModels) -> Unit,
    onPromptsChange: ((PromptPreferences) -> PromptPreferences) -> Unit,
    modifier: Modifier = Modifier,
) {
    val pagerState = rememberPagerState { ModelSettingTab.entries.size }
    Column(modifier = modifier.fillMaxSize()) {
        PagerTabs(
            pagerState = pagerState,
            tabs = ModelSettingTab.entries,
            modifier = Modifier.padding(bottom = 4.dp),
            contentPadding = PaddingValues(horizontal = 16.dp),
        )

        HorizontalPager(
            state = pagerState,
            modifier = Modifier.fillMaxWidth().weight(1f),
        ) { page ->
            when (ModelSettingTab.entries[page]) {
                ModelSettingTab.MODEL -> DefaultModelSettings(models, providers, onModelsChange)
                ModelSettingTab.PROMPT -> PromptSettings(prompts, onPromptsChange)
            }
        }
    }
}
