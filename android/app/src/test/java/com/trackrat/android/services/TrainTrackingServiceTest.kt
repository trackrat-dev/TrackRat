package com.trackrat.android.services

import com.trackrat.android.data.models.DataFreshnessV2
import com.trackrat.android.data.models.LineInfo
import com.trackrat.android.data.models.RouteInfoV2
import com.trackrat.android.data.models.StationInfo
import com.trackrat.android.data.models.StopDetail
import com.trackrat.android.data.models.TrainDetailV2
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Unit tests for [TrainTrackingService.shouldStopTracking].
 */
class TrainTrackingServiceTest {

    private fun makeStop(code: String, seq: Int, departed: Boolean) = StopDetail(
        station = StationInfo(code = code, name = code),
        stopSequence = seq,
        scheduledArrival = null,
        scheduledDeparture = null,
        updatedArrival = null,
        updatedDeparture = null,
        actualArrival = null,
        actualDeparture = null,
        track = null,
        trackAssignedAt = null,
        rawStatus = null,
        hasDepartedStation = departed,
        predictedArrival = null,
        predictedArrivalSamples = null
    )

    private fun makeTrain(
        stops: List<StopDetail>,
        rawTrainState: String? = "IN TRANSIT"
    ) = TrainDetailV2(
        trainId = "3821",
        journeyDate = "2026-12-05",
        line = LineInfo(code = "NEC", name = "Northeast Corridor", color = "#EE352E"),
        route = RouteInfoV2(
            origin = "New York Penn",
            destination = "Trenton",
            originCode = "NY",
            destinationCode = "TR"
        ),
        trainPosition = null,
        stops = stops,
        dataFreshness = DataFreshnessV2(
            lastUpdated = "2026-12-05T12:00:00-05:00",
            ageSeconds = 10,
            updateCount = 1,
            collectionMethod = "scheduled"
        ),
        dataSource = "NJT",
        rawTrainState = rawTrainState,
        isCancelled = false,
        isCompleted = false,
        progress = null,
        predictedArrival = null
    )

    @Test
    fun `does not stop on uncollected 1-stop discovery row when destination is missing`() {
        val train = makeTrain(stops = listOf(makeStop("NY", seq = 1, departed = false)))

        assertFalse(TrainTrackingService.shouldStopTracking(train, destinationCode = "TR"))
    }

    @Test
    fun `does not stop on uncollected 1-stop discovery row even after origin has departed`() {
        val train = makeTrain(stops = listOf(makeStop("NY", seq = 1, departed = true)))

        assertFalse(TrainTrackingService.shouldStopTracking(train, destinationCode = "TR"))
    }

    @Test
    fun `does not stop when stop list is empty`() {
        val train = makeTrain(stops = emptyList())

        assertFalse(TrainTrackingService.shouldStopTracking(train, destinationCode = "TR"))
    }

    @Test
    fun `does not stop while train is still en route to destination`() {
        val train = makeTrain(
            stops = listOf(
                makeStop("NY", seq = 1, departed = true),
                makeStop("NP", seq = 2, departed = false),
                makeStop("TR", seq = 3, departed = false)
            )
        )

        assertFalse(TrainTrackingService.shouldStopTracking(train, destinationCode = "TR"))
    }

    @Test
    fun `stops when destination stop has departed`() {
        val train = makeTrain(
            stops = listOf(
                makeStop("NY", seq = 1, departed = true),
                makeStop("NP", seq = 2, departed = true),
                makeStop("TR", seq = 3, departed = false)
            )
        )

        assertTrue(TrainTrackingService.shouldStopTracking(train, destinationCode = "NP"))
    }

    @Test
    fun `stops when raw train state reports arrival at destination`() {
        val train = makeTrain(
            stops = listOf(makeStop("NY", seq = 1, departed = true)),
            rawTrainState = "ARRIVED TR"
        )

        assertTrue(TrainTrackingService.shouldStopTracking(train, destinationCode = "TR"))
    }

    @Test
    fun `does not treat blank destination code as matching arrived status`() {
        val train = makeTrain(
            stops = listOf(makeStop("NY", seq = 1, departed = false)),
            rawTrainState = "ARRIVED NY"
        )

        assertFalse(TrainTrackingService.shouldStopTracking(train, destinationCode = ""))
    }
}
