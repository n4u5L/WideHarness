package com.wideharness.frontend

import android.content.Context
import android.util.Log
import androidx.datastore.core.CorruptionException
import androidx.datastore.core.DataStore
import androidx.datastore.core.handlers.ReplaceFileCorruptionHandler
import androidx.datastore.preferences.core.PreferenceDataStoreFactory
import androidx.datastore.preferences.core.Preferences
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.emptyPreferences
import androidx.datastore.preferences.preferencesDataStoreFile
import java.io.File
import java.io.IOException
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.retryWhen
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext

// Adapted from RikkaHub's SettingsStore to the WideHarness frontend settings model.
internal class FrontendSettingsStore private constructor(
    private val dataStore: DataStore<Preferences>,
    scope: CoroutineScope,
) {
    private val state = MutableStateFlow<FrontendSettings?>(null)
    val settingsFlow = state.asStateFlow()
    private val stateLock = Any()
    private val persistMutex = Mutex()
    private var persisted: FrontendSettings? = null

    init {
        scope.launch(Dispatchers.Default) {
            state.value = try {
                val preferences = dataStore.data.retryWhen { error, attempt ->
                    val retry = error is IOException && error !is CorruptionException && attempt < 3
                    if (retry) delay(100L shl attempt.toInt())
                    retry
                }.first()
                preferences.readFrontendSettings()
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                Log.e(TAG, "Failed to load settings (${error.javaClass.simpleName})")
                Runtime.getRuntime().halt(1)
                throw error
            }
        }
    }

    suspend fun awaitLoaded(): FrontendSettings = settingsFlow.filterNotNull().first()

    suspend fun update(transform: (FrontendSettings) -> FrontendSettings) {
        if (state.value == null) awaitLoaded()
        synchronized(stateLock) {
            state.value = transform(checkNotNull(state.value))
        }
        withContext(NonCancellable + Dispatchers.Default) {
            persistMutex.withLock {
                val latest = checkNotNull(state.value)
                val base = persisted
                if (latest != base) {
                    dataStore.edit { it.writeFrontendSettings(latest, base) }
                    persisted = latest
                }
            }
        }
    }

    companion object {
        private const val TAG = "FrontendSettingsStore"
        private var instance: FrontendSettingsStore? = null

        @Synchronized
        fun get(context: Context): FrontendSettingsStore {
            return instance ?: FrontendSettingsStore(
                createDataStore(context.applicationContext),
                CoroutineScope(SupervisorJob() + Dispatchers.Default),
            ).also { instance = it }
        }

        private fun createDataStore(context: Context): DataStore<Preferences> {
            val file = context.preferencesDataStoreFile("settings")
            return PreferenceDataStoreFactory.create(
                corruptionHandler = ReplaceFileCorruptionHandler { error ->
                    Log.e(TAG, "Settings DataStore is corrupt", error)
                    runCatching {
                        file.copyTo(File(file.parentFile, "${file.name}.corrupt-${System.currentTimeMillis()}"))
                    }.onFailure {
                        Log.e(TAG, "Failed to back up the corrupt settings file", it)
                    }
                    emptyPreferences()
                },
                produceFile = { file },
            )
        }
    }
}
