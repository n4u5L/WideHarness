// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: app/src/main/java/me/rerere/rikkahub/ui/components/message/ChatMessageNerdLine.kt
// Adapted by WideHarness on 2026-11-27.

package me.rerere.rikkahub.ui.components.message

import me.rerere.rikkahub.ui.context.LocalDisplaySettings
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.LocalContentColor
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ProvideTextStyle
import androidx.compose.material3.RichTooltip
import androidx.compose.material3.Text
import androidx.compose.material3.TooltipAnchorPosition
import androidx.compose.material3.TooltipBox
import androidx.compose.material3.TooltipDefaults
import androidx.compose.material3.rememberTooltipState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import me.rerere.ai.core.GenerationStats
import me.rerere.ai.core.MessageRole
import me.rerere.ai.core.TokenUsage
import me.rerere.ai.ui.UIMessage
import me.rerere.ai.ui.UIMessagePart
import me.rerere.hugeicons.HugeIcons
import me.rerere.hugeicons.stroke.Layers01
import me.rerere.hugeicons.stroke.Zap
import me.rerere.rikkahub.R
import me.rerere.rikkahub.utils.formatNumber
import me.rerere.rikkahub.utils.toFixed
import java.text.NumberFormat
import java.util.Locale

/**
 * 显示消息的技术统计信息（如 token 使用量），点击查看详情
 *
 * 多轮工具调用时 usage 是各步累计值，行内只显示最后一次请求的上下文占用，累计值放在详情里。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ChatMessageNerdLine(
    message: UIMessage,
    contextWindowTokens: Int? = null,
    modifier: Modifier = Modifier,
    color: Color = MaterialTheme.colorScheme.secondary.copy(alpha = 0.5f),
) {
    val settings = LocalDisplaySettings.current
    if (!settings.showTokenUsage || message.role != MessageRole.ASSISTANT || message.isNoticeOnly) return
    if (message.generationStats == null && message.lastUsage == null && message.usage == null) return

    val stats = remember(message.generationStats, message.usage, message.lastUsage, message.stepCount) {
        message.generationStats ?: GenerationStats(
            steps = message.stepCount ?: 1,
            last = (message.lastUsage ?: message.usage?.takeIf { (message.stepCount ?: 1) == 1 })?.legacyCounts(),
            total = message.usage?.legacyCounts(),
        )
    }
    val hasText = remember(message.parts) { message.parts.any { it is UIMessagePart.Text && it.text.isNotBlank() } }
    val tps = stats.outputWindowNs?.takeIf { it > 0 }?.let { window ->
        stats.timedOutputTokens?.takeIf { it > 0 }?.let { it * 1e9 / window }
    }
    val unknown = stringResource(R.string.chat_message_usage_unknown)
    val speed = tps?.let { "${it.fixedOne()} tok/s" } ?: "— tok/s"
    val firstText = stats.firstTextNs?.let { "${(it / 1e9).fixedOne()} s" } ?: unknown
    // 消息里的模型快照不带上下文窗口，只能从设置里按 ID 找；模型被删了就不显示窗口大小
    val contextLength = contextWindowTokens?.takeIf { it > 0 }
    val tooltipState = rememberTooltipState(isPersistent = true)
    val scope = rememberCoroutineScope()

    TooltipBox(
        positionProvider = TooltipDefaults.rememberTooltipPositionProvider(TooltipAnchorPosition.Above),
        tooltip = {
            RichTooltip(
                title = { Text(stringResource(R.string.chat_message_usage_title)) },
            ) {
                UsageDetails(stats, contextLength, speed, firstText.takeIf { hasText }, unknown)
            }
        },
        state = tooltipState,
        enableUserInput = false,
        modifier = modifier,
    ) {
        ProvideTextStyle(MaterialTheme.typography.labelSmall.copy(color = color)) {
            CompositionLocalProvider(LocalContentColor provides color) {
                FlowRow(
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                    itemVerticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier
                        .clip(RoundedCornerShape(8.dp))
                        .clickable { scope.launch { tooltipState.show() } }
                        .padding(horizontal = 4.dp, vertical = 2.dp),
                ) {
                    StatsItem(
                        icon = { StatsIcon(HugeIcons.Zap, stringResource(R.string.chat_message_usage_speed)) },
                        content = { Text(text = speed) },
                    )
                    StatsItem(
                        icon = { StatsIcon(HugeIcons.Layers01, stringResource(R.string.chat_message_usage_context)) },
                        content = {
                            val context = stats.last?.context?.asTokenK() ?: unknown
                            val label = stringResource(R.string.chat_message_usage_context_short, context)
                            val cached = stats.last?.cached
                            val cacheLabel = when {
                                cached == null -> stringResource(R.string.chat_message_usage_cached_unknown)
                                cached > 0 -> stringResource(R.string.chat_message_usage_cached_short, cached.asTokenK())
                                else -> null
                            }
                            Text(text = cacheLabel?.let { stringResource(R.string.chat_message_usage_context_with_cache, label, it) } ?: label)
                        },
                    )
                    if (hasText) Text(text = stringResource(R.string.chat_message_usage_first_text_short, firstText))
                }
            }
        }
    }
}

@Composable
private fun UsageDetails(stats: GenerationStats, contextLength: Int?, speed: String, firstText: String?, unknown: String) {
    Column(
        verticalArrangement = Arrangement.spacedBy(2.dp),
        modifier = Modifier.padding(vertical = 4.dp),
    ) {
        val total = stats.total
        val last = stats.last
        if (last?.input != null && last.output != null) {
            ContextUsageBar(last, last.input, last.output, contextLength, modifier = Modifier.padding(bottom = 8.dp))
        } else {
            UsageDetailRow(stringResource(R.string.chat_message_usage_context), unknown)
            last?.input?.let { UsageDetailRow(stringResource(R.string.chat_message_usage_input), it.exact()) }
            last?.output?.let { UsageDetailRow(stringResource(R.string.chat_message_usage_output), it.exact()) }
        }
        if (last?.context == null || last.cached == null) {
            UsageDetailRow(stringResource(R.string.chat_message_usage_cached), last?.cached?.exact() ?: unknown)
        }
        if (stats.steps > 1) {
            UsageDetailRow(stringResource(R.string.chat_message_usage_step_count), stats.steps.toString())
            UsageDetailRow(stringResource(R.string.chat_message_usage_total_input), total?.input?.exact() ?: unknown)
            if (total?.cached != 0L) {
                UsageDetailRow(stringResource(R.string.chat_message_usage_total_cached), total?.cached?.exact() ?: unknown)
            }
            UsageDetailRow(stringResource(R.string.chat_message_usage_total_output), total?.output?.exact() ?: unknown)
        }
        UsageDetailRow(stringResource(R.string.chat_message_usage_speed), speed)
        if (firstText != null) UsageDetailRow(stringResource(R.string.chat_message_usage_first_text), firstText)
        stats.outputWindowNs?.let { window ->
            UsageDetailRow(stringResource(R.string.chat_message_usage_duration), "${(window / 1e9).fixedOne()} s")
        }
    }
}

private data class UsageSegment(val label: String, val tokens: Long, val color: Color)

/**
 * 最后一次请求的上下文占用：缓存命中、未命中的输入、输出依次排开，剩下的是窗口里的空余
 */
@Composable
private fun ContextUsageBar(
    lastUsage: GenerationStats.Counts,
    input: Long,
    output: Long,
    contextLength: Int?,
    modifier: Modifier = Modifier,
) {
    val colorScheme = MaterialTheme.colorScheme
    val segments = listOf(
        UsageSegment(stringResource(R.string.chat_message_usage_cached), lastUsage.cached ?: 0, colorScheme.primary),
        UsageSegment(
            stringResource(R.string.chat_message_usage_input),
            input - (lastUsage.cached ?: 0),
            colorScheme.primary.copy(alpha = 0.45f),
        ),
        UsageSegment(stringResource(R.string.chat_message_usage_output), output, colorScheme.tertiary),
    ).filter { it.tokens > 0 }
    val contextTokens = input + output
    // 窗口未知或已经超出时，占用本身铺满整条
    val capacity = maxOf(contextLength?.toLong() ?: 0, contextTokens, 1)
    val hasFreeSpace = capacity > contextTokens
    val trackColor = colorScheme.surfaceContainerHighest

    Column(
        verticalArrangement = Arrangement.spacedBy(6.dp),
        modifier = modifier,
    ) {
        Row(modifier = Modifier.fillMaxWidth()) {
            Text(
                text = stringResource(R.string.chat_message_usage_context),
                color = LocalContentColor.current.copy(alpha = 0.7f),
                modifier = Modifier.weight(1f),
            )
            if (contextLength != null) {
                val fraction = contextTokens.toFloat() / contextLength
                Text(
                    text = "${contextTokens.asTokenK()} / ${contextLength.formatNumber()} · ${(fraction * 100).toFixed(0)}%",
                    color = if (fraction >= 0.9f) colorScheme.error else Color.Unspecified,
                )
            } else {
                Text(text = contextTokens.exact())
            }
        }
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(8.dp)
        ) {
            val gap = 2.dp.toPx()
            val radius = CornerRadius(size.height / 2)
            // 每段之间留出间隔；还有空余时最后一段和空余之间也要留
            val gaps = if (hasFreeSpace) segments.size else segments.size - 1
            val available = size.width - gap * gaps
            var x = 0f
            segments.forEach { segment ->
                if (x >= size.width) return@forEach
                // 太小的段至少画成一个圆点，不然看不出来
                val width = (segment.tokens.toFloat() / capacity * available).coerceAtLeast(size.height)
                drawRoundRect(
                    color = segment.color,
                    topLeft = Offset(x, 0f),
                    size = Size(width.coerceAtMost(size.width - x), size.height),
                    cornerRadius = radius,
                )
                x += width + gap
            }
            if (hasFreeSpace && x < size.width) {
                drawRoundRect(
                    color = trackColor,
                    topLeft = Offset(x, 0f),
                    size = Size(size.width - x, size.height),
                    cornerRadius = radius,
                )
            }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            segments.forEach { segment ->
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(4.dp),
                ) {
                    Box(
                        modifier = Modifier
                            .size(6.dp)
                            .background(segment.color, CircleShape)
                    )
                    Text(
                        text = "${segment.label} ${segment.tokens.exact()}",
                        style = MaterialTheme.typography.labelSmall,
                    )
                }
            }
        }
    }
}

@Composable
private fun UsageDetailRow(label: String, value: String) {
    Row(
        horizontalArrangement = Arrangement.spacedBy(16.dp, Alignment.Start),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Text(
            text = label,
            color = LocalContentColor.current.copy(alpha = 0.7f),
            modifier = Modifier.weight(1f),
        )
        Text(text = value)
    }
}

@Composable
private fun StatsIcon(imageVector: ImageVector, contentDescription: String) {
    Icon(
        imageVector = imageVector,
        contentDescription = contentDescription,
        modifier = Modifier.size(12.dp)
    )
}

@Composable
fun StatsItem(
    icon: @Composable () -> Unit,
    content: @Composable () -> Unit
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(1.dp),
    ) {
        icon()
        content()
    }
}

private fun TokenUsage.legacyCounts() = GenerationStats.Counts(
    input = promptTokens.toLong(), output = completionTokens.toLong(),
    cached = cachedTokens.toLong().takeIf { it in 1..promptTokens.toLong() },
)

private fun Long.asTokenK(): String {
    val tenths = this / 100 + if (this % 100 >= 50) 1 else 0
    return "${tenths / 10}.${tenths % 10}K"
}

private fun Double.fixedOne(): String = String.format(Locale.ROOT, "%.1f", this)

private fun Long.exact(): String = NumberFormat.getIntegerInstance().format(this)
