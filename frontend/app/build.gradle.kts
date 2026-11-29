plugins {
    id("com.android.library")
    id("org.jetbrains.kotlin.plugin.compose")
}

android.namespace = "com.wideharness.frontend"

dependencies {
    api("androidx.activity:activity:1.13.0")
    implementation(project(":frontend:components"))
    implementation("androidx.activity:activity-compose:1.13.0")
    implementation("androidx.datastore:datastore-preferences:1.3.0")
    implementation("androidx.lifecycle:lifecycle-viewmodel-ktx:2.11.0")
    implementation("com.github.rikkahub:hugeicons-compose:1.5")
}
