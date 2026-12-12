package com.trackrat.android.data.mappers

import com.trackrat.android.data.models.DepartureFreshness
import com.trackrat.android.data.models.DepartureV2
import com.trackrat.android.data.models.LineInfo
import com.trackrat.android.data.models.StationTime
import com.trackrat.android.data.models.TrainPosition
import com.trackrat.android.utils.Constants
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Test
import java.time.ZonedDateTime

/**
 * Unit tests for [TrainMappers.departureToTrain] delay and status derivation.
 */
class TrainMappersTest {

    private val baseTime = ZonedDateTime.of(2026, 12, 5, 10, 0, 0, 0, Constants.EASTERN_ZONE)

    private fun makeDeparture(
        scheduledTime: ZonedDateTime? = baseTime,
        updatedTime: ZonedDateTime? = null,
        actualTime: ZonedDateTime? = null,
        isCancelled: Boolean = false,
        trainPosition: TrainPosition? = null
    ) = DepartureV2(
        trainId = "3821",
        line = LineInfo(code = "NEC", name = "Northeast Corridor", color = "#EE352E"),
        destination = "Trenton",
        departure = StationTime(
            code = "NY",
            name = "New York Penn",
            scheduledTime = scheduledTime,
            updatedTime = updatedTime,
            actualTime = actualTime,
            track = "7"
        ),
        arrival = StationTime(
            code = "TR",
            name = "Trenton",
            scheduledTime = baseTime.plusHours(1),
            updatedTime = null,
            actualTime = null,
            track = null
        ),
        trainPosition = trainPosition,
        dataFreshness = DepartureFreshness(
            lastUpdated = baseTime.minusMinutes(1),
            ageSeconds = 60,
            updateCount = 3,
            collectionMethod = "scheduled"
        ),
        dataSource = "NJT",
        isCancelled = isCancelled,
        progress = null,
        predictedArrival = null
    )

    @Test
    fun `cancelled train reports CANCELLED status even when delayed`() {
        val departure = makeDeparture(
            updatedTime = baseTime.plusMinutes(15),
            isCancelled = true
        )

        val train = TrainMappers.departureToTrain(departure, fromStationCode = "NY")

        assertEquals(Constants.TrainStatus.CANCELLED, train.status)
        assertEquals("Cancelled", TrainMappers.getDisplayStatus(train))
        assertEquals(Constants.TrainStatus.CANCELLED, train.statusV2?.status)
    }

    @Test
    fun `upcoming delayed train derives delay from updatedTime vs scheduledTime`() {
        val departure = makeDeparture(
            scheduledTime = baseTime,
            updatedTime = baseTime.plusMinutes(12),
            actualTime = null
        )

        val train = TrainMappers.departureToTrain(departure, fromStationCode = "NY")

        assertEquals(Constants.TrainStatus.DELAYED, train.status)
        assertEquals("Delayed 12 min", TrainMappers.getDisplayStatus(train))
        assertNotNull(train.statusV2)
        assertEquals(Constants.TrainStatus.DELAYED, train.statusV2?.status)
    }

    @Test
    fun `actualTime takes precedence over updatedTime when computing delay`() {
        val departure = makeDeparture(
            scheduledTime = baseTime,
            updatedTime = baseTime.plusMinutes(2),
            actualTime = baseTime.plusMinutes(7)
        )

        val train = TrainMappers.departureToTrain(departure, fromStationCode = "NY")

        assertEquals(Constants.TrainStatus.DELAYED, train.status)
        assertEquals("Delayed 7 min", TrainMappers.getDisplayStatus(train))
    }

    @Test
    fun `on-time and early departures report ON TIME`() {
        val onTime = TrainMappers.departureToTrain(
            makeDeparture(scheduledTime = baseTime, updatedTime = baseTime),
            fromStationCode = "NY"
        )
        val early = TrainMappers.departureToTrain(
            makeDeparture(scheduledTime = baseTime, updatedTime = baseTime.minusMinutes(2)),
            fromStationCode = "NY"
        )
        val subMinuteLate = TrainMappers.departureToTrain(
            makeDeparture(scheduledTime = baseTime, updatedTime = baseTime.plusSeconds(45)),
            fromStationCode = "NY"
        )
        val scheduledOnly = TrainMappers.departureToTrain(
            makeDeparture(scheduledTime = baseTime, updatedTime = null, actualTime = null),
            fromStationCode = "NY"
        )

        listOf(onTime, early, subMinuteLate, scheduledOnly).forEach { train ->
            assertEquals(Constants.TrainStatus.ON_TIME, train.status)
            assertEquals("On Time", TrainMappers.getDisplayStatus(train))
        }
    }

    @Test
    fun `train position is mapped into statusV2 even before actualTime is recorded`() {
        val departure = makeDeparture(
            updatedTime = baseTime.plusMinutes(5),
            actualTime = null,
            trainPosition = TrainPosition(
                lastDepartedStationCode = "NY",
                atStationCode = null,
                nextStationCode = "SEC",
                betweenStations = true
            )
        )

        val train = TrainMappers.departureToTrain(departure, fromStationCode = "NY")

        assertEquals("Between NY and SEC", train.statusV2?.location)
    }
}
