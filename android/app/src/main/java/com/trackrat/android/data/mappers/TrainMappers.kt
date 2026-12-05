package com.trackrat.android.data.mappers

import com.trackrat.android.data.models.DepartureV2
import com.trackrat.android.data.models.StatusV2
import com.trackrat.android.data.models.TrainV2
import com.trackrat.android.utils.Constants
import java.time.Duration
import java.time.ZonedDateTime

/**
 * Utility functions for converting between different train data models
 * This centralizes mapping logic that was previously scattered across ViewModels
 */
object TrainMappers {

    internal fun calculateDelayMinutes(departure: DepartureV2): Long {
        val scheduled = departure.departure.scheduledTime ?: return 0L
        val effective = departure.departure.actualTime ?: departure.departure.updatedTime ?: return 0L
        return Duration.between(scheduled, effective).toMinutes().coerceAtLeast(0L)
    }

    /**
     * Convert DepartureV2 from API to TrainV2 for UI compatibility
     * Originally from TrainListViewModel.convertDepartureToTrain()
     */
    fun departureToTrain(departure: DepartureV2, fromStationCode: String): TrainV2 {
        val delayMinutes = calculateDelayMinutes(departure)
        val status = when {
            departure.isCancelled -> Constants.TrainStatus.CANCELLED
            delayMinutes > 0 -> Constants.TrainStatus.DELAYED
            else -> Constants.TrainStatus.ON_TIME
        }
        val enhancedStatus = when {
            departure.isCancelled -> "Cancelled"
            delayMinutes > 0 -> "Delayed $delayMinutes min"
            else -> "On Time"
        }

        return TrainV2(
            trainId = departure.trainId,
            trainNumber = departure.trainId, // Use trainId as trainNumber
            lineCode = departure.line.code,
            lineName = departure.line.name ?: departure.line.code ?: "Unknown",
            direction = null, // Not available in DepartureV2
            originStationCode = departure.departure.code,
            originStationName = departure.departure.name,
            terminalStationCode = departure.arrival.code,
            terminalStationName = departure.arrival.name,
            destination = departure.destination ?: departure.arrival.name,
            scheduledDeparture = departure.departure.scheduledTime
                ?: departure.departure.updatedTime
                ?: departure.departure.actualTime
                ?: ZonedDateTime.now(Constants.EASTERN_ZONE),
            scheduledArrival = departure.arrival.scheduledTime,
            status = status,
            statusV2 = StatusV2(
                status = status,
                enhancedStatus = enhancedStatus,
                location = departure.trainPosition?.let { pos ->
                    when {
                        pos.atStationCode != null -> "At ${pos.atStationCode}"
                        pos.betweenStations -> "Between ${pos.lastDepartedStationCode} and ${pos.nextStationCode}"
                        else -> null
                    }
                },
                lastUpdate = departure.dataFreshness.lastUpdated.toString()
            ),
            progress = departure.progress,
            track = departure.departure.track,
            trackChange = false,
            stops = emptyList(), // No stops data in departure response
            dataSource = departure.dataSource,
            isCancelled = departure.isCancelled,
            isCompleted = false, // Not known from departure
            prediction = null // No prediction data in DepartureV2
        )
    }
    
    /**
     * Get display-friendly status string for a TrainV2
     * Prefers statusV2 when available, falls back to basic status
     */
    fun getDisplayStatus(train: TrainV2): String {
        return train.statusV2?.enhancedStatus ?: train.status
    }
    
    /**
     * Check if a train is in boarding state
     */
    fun isBoarding(train: TrainV2): Boolean {
        val status = train.statusV2?.status ?: train.status
        return status.equals("BOARDING", ignoreCase = true) || 
               status.equals("ALL ABOARD", ignoreCase = true)
    }
}