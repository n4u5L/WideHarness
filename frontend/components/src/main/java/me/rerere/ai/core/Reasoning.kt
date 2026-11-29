// RikkaHub 3.3.1 (2435dbdf4690fe26d424b8d1ab778bcde9c6cd75), AGPL-3.0
// Upstream: ai/src/main/java/me/rerere/ai/core/Reasoning.kt

package me.rerere.ai.core

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable

@Serializable
enum class ReasoningLevel(
    val budgetTokens: Int,
    val effort: String
) {
    @SerialName("off")
    OFF(0, "none"),

    @SerialName("auto")
    AUTO(-1, "auto"),

    @SerialName("low")
    LOW(1_000, "low"),

    @SerialName("medium")
    MEDIUM(2_000, "medium"),

    @SerialName("high")
    HIGH(8_000, "high"),

    @SerialName("xhigh")
    XHIGH(16_000, "xhigh"),

    @SerialName("max")
    MAX(32_000, "max");

    val isEnabled: Boolean
        get() = this != OFF

    companion object {
        fun fromBudgetTokens(budgetTokens: Int?): ReasoningLevel {
            return entries.minByOrNull {
                kotlin.math.abs(
                    it.budgetTokens - (budgetTokens ?: AUTO.budgetTokens)
                )
            } ?: AUTO
        }
    }
}
