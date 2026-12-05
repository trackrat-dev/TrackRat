package com.trackrat.android.services

import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.content.ContextCompat
import com.trackrat.android.data.models.ApiResult
import com.trackrat.android.data.models.TrainDetailV2
import com.trackrat.android.data.repository.TrackRatRepository
import com.trackrat.android.utils.Constants
import dagger.hilt.android.AndroidEntryPoint
import kotlinx.coroutines.*
import java.time.LocalDate
import javax.inject.Inject

@AndroidEntryPoint
class TrainTrackingService : Service() {

    @Inject lateinit var repository: TrackRatRepository
    @Inject lateinit var trackingStateRepository: TrackingStateRepository
    @Inject lateinit var notificationManager: TrainTrackingNotificationManager

    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var updateJob: Job? = null

    companion object {
        const val NOTIFICATION_ID = 1001
        const val UPDATE_INTERVAL_MS = 30_000L // 30 seconds
        const val ACTION_STOP_TRACKING = "com.trackrat.android.STOP_TRACKING"

        private const val EXTRA_TRAIN_ID = "train_id"
        private const val EXTRA_ORIGIN_CODE = "origin_code"
        private const val EXTRA_DESTINATION_CODE = "destination_code"
        private const val EXTRA_ORIGIN_NAME = "origin_name"
        private const val EXTRA_DESTINATION_NAME = "destination_name"

        fun startTracking(
            context: Context,
            trainId: String,
            originCode: String,
            destinationCode: String,
            originName: String,
            destinationName: String
        ) {
            val intent = Intent(context, TrainTrackingService::class.java).apply {
                putExtra(EXTRA_TRAIN_ID, trainId)
                putExtra(EXTRA_ORIGIN_CODE, originCode)
                putExtra(EXTRA_DESTINATION_CODE, destinationCode)
                putExtra(EXTRA_ORIGIN_NAME, originName)
                putExtra(EXTRA_DESTINATION_NAME, destinationName)
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stopTracking(context: Context) {
            val intent = Intent(context, TrainTrackingService::class.java).apply {
                action = ACTION_STOP_TRACKING
            }
            context.startService(intent)
        }

        internal fun shouldStopTracking(train: TrainDetailV2, destinationCode: String): Boolean {
            // Check if train has arrived at destination
            val destinationStop = train.stops.find { it.station.code == destinationCode }
            if (destinationStop != null && destinationStop.hasDepartedStation) {
                return true // Journey complete
            }

            // Check if train status indicates completion
            val status = train.rawTrainState ?: ""
            if (destinationCode.isNotBlank() &&
                status.contains("ARRIVED", ignoreCase = true) &&
                status.contains(destinationCode, ignoreCase = true)) {
                return true
            }

            // Check if train has moved past the destination stop; do not stop if
            // stops are incomplete (e.g. 1-stop NJT discovery rows where destination is absent)
            val nextStopIndex = train.stops.indexOfFirst { !it.hasDepartedStation }
            val destIndex = train.stops.indexOfLast { it.station.code == destinationCode }
            if (nextStopIndex == -1 || destIndex == -1) {
                return false
            }
            return nextStopIndex > destIndex
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        notificationManager.createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP_TRACKING -> {
                stopTracking()
                return START_NOT_STICKY
            }
        }

        val trainId = intent?.getStringExtra(EXTRA_TRAIN_ID) ?: run {
            stopSelf()
            return START_NOT_STICKY
        }

        val originCode = intent.getStringExtra(EXTRA_ORIGIN_CODE) ?: run {
            stopSelf()
            return START_NOT_STICKY
        }

        val destinationCode = intent.getStringExtra(EXTRA_DESTINATION_CODE) ?: run {
            stopSelf()
            return START_NOT_STICKY
        }

        val originName = intent.getStringExtra(EXTRA_ORIGIN_NAME) ?: ""
        val destinationName = intent.getStringExtra(EXTRA_DESTINATION_NAME) ?: ""

        // Start in foreground immediately with initial notification
        val initialNotification = notificationManager.buildInitialNotification(
            trainId = trainId,
            origin = originName,
            destination = destinationName
        )

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIFICATION_ID, initialNotification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIFICATION_ID, initialNotification)
        }

        // Save tracking state
        serviceScope.launch {
            trackingStateRepository.setTracking(
                trainId = trainId,
                originCode = originCode,
                destinationCode = destinationCode,
                originName = originName,
                destinationName = destinationName
            )
        }

        // Start periodic updates
        startPeriodicUpdates(trainId, originCode, destinationCode)

        return START_REDELIVER_INTENT
    }

    private fun startPeriodicUpdates(trainId: String, originCode: String, destinationCode: String) {
        updateJob?.cancel()
        updateJob = serviceScope.launch {
            while (isActive) {
                updateTrainStatus(trainId, originCode, destinationCode)
                delay(UPDATE_INTERVAL_MS)
            }
        }
    }

    private suspend fun updateTrainStatus(trainId: String, originCode: String, destinationCode: String) {
        try {
            // Fetch train details with current Eastern Time date
            val currentDate = LocalDate.now(Constants.EASTERN_ZONE).toString()
            when (val result = repository.getTrainDetails(trainId, date = currentDate, refresh = true)) {
                is ApiResult.Success -> {
                    val train = result.data.train

                    // Check if journey is complete or should stop
                    if (shouldStopTracking(train, destinationCode)) {
                        withContext(Dispatchers.Main) {
                            stopTracking()
                        }
                        return
                    }

                    // Update notification with new train data
                    val notification = notificationManager.buildTrackingNotification(
                        train = train,
                        originCode = originCode,
                        destinationCode = destinationCode
                    )

                    val androidNotificationManager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
                    androidNotificationManager.notify(NOTIFICATION_ID, notification)

                    // Update state
                    trackingStateRepository.updateLastTrainData(train)
                }
                is ApiResult.Error -> {
                    println("Error fetching train details: ${result.exception.message}")
                }
                is ApiResult.Loading -> {
                    // Shouldn't happen
                }
            }
        } catch (e: Exception) {
            println("Error updating train status: ${e.message}")
        }
    }

    private fun stopTracking() {
        // Cancel updates
        updateJob?.cancel()

        // Remove foreground notification immediately
        stopForeground(STOP_FOREGROUND_REMOVE)

        // Clear tracking state before stopping the service so onDestroy() doesn't cancel the write
        serviceScope.launch {
            try {
                trackingStateRepository.clearTracking()
            } finally {
                withContext(Dispatchers.Main) {
                    stopSelf()
                }
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        serviceScope.cancel()
    }
}