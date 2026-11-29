plugins {
    id("com.android.library")
    id("org.jetbrains.kotlin.plugin.compose")
}

android.namespace = "me.rerere.ui"

dependencies {
    api(platform("androidx.compose:compose-bom:2026.09.00"))
    api("androidx.compose.foundation:foundation")
    api("androidx.compose.material3:material3:1.5.0-rc01")
    api("androidx.compose.ui:ui")
    api("androidx.ink:ink-brush:1.1.0-alpha10")
    api("androidx.ink:ink-strokes:1.1.0-alpha10")
    implementation("androidx.activity:activity-compose:1.13.0")
    implementation("androidx.compose.ui:ui-tooling-preview")
    implementation("androidx.core:core-ktx:1.19.1")
    implementation("androidx.exifinterface:exifinterface:1.4.2")
    implementation("androidx.ink:ink-authoring-compose:1.1.0-alpha10")
    implementation("androidx.ink:ink-geometry:1.1.0-alpha10")
    implementation("androidx.ink:ink-rendering:1.1.0-alpha10")
    implementation("com.github.rikkahub:hugeicons-compose:1.5")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.12.0")
}
