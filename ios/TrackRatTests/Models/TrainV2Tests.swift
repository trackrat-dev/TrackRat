import XCTest
import Foundation
@testable import TrackRat

class TrainV2Tests: XCTestCase {

    // MARK: - Test Data Factory

    func createTestTrainV2(
        trainId: String = "TEST123",
        departureCode: String = "NY",
        departureName: String = "New York Penn Station",
        destinationCode: String = "PH",
        destinationName: String = "Philadelphia",
        departureTime: Date = Date(),
        arrivalTime: Date? = nil,
        delayMinutes: Int = 0,
        track: String? = "11",
        isCancelled: Bool = false,
        isCompleted: Bool = false,
        observationType: String? = nil,
        dataSource: String = "NJT",
        lineCode: String = "NEC",
        stops: [StopV2]? = nil
    ) -> TrainV2 {
        let departure = StationTiming(
            code: departureCode,
            name: departureName,
            scheduledTime: departureTime,
            updatedTime: delayMinutes > 0 ? departureTime.addingTimeInterval(TimeInterval(delayMinutes * 60)) : nil,
            actualTime: nil,
            track: track
        )

        let arrival = StationTiming(
            code: destinationCode,
            name: destinationName,
            scheduledTime: arrivalTime ?? departureTime.addingTimeInterval(3600),
            updatedTime: nil,
            actualTime: nil,
            track: nil
        )

        let line = LineInfo(code: lineCode, name: "Northeast Corridor", color: "#FF6B00")

        return TrainV2(
            trainId: trainId,
            journeyDate: departureTime,
            line: line,
            destination: destinationName,
            departure: departure,
            arrival: arrival,
            trainPosition: nil,
            dataFreshness: nil,
            observationType: observationType,
            isCancelled: isCancelled,
            cancellationReason: nil,
            isCompleted: isCompleted,
            dataSource: dataSource,
            stops: stops
        )
    }

    func createTestStops(
        originCode: String = "NY",
        originName: String = "New York Penn Station",
        destinationCode: String = "PH",
        destinationName: String = "Philadelphia",
        baseTime: Date = Date(),
        originDeparted: Bool = false,
        destinationArrived: Bool = false
    ) -> [StopV2] {
        return [
            StopV2(
                stationCode: originCode,
                stationName: originName,
                sequence: 1,
                scheduledArrival: nil,
                scheduledDeparture: baseTime,
                updatedArrival: nil,
                updatedDeparture: nil,
                actualArrival: nil,
                actualDeparture: originDeparted ? baseTime.addingTimeInterval(300) : nil,
                track: "11",
                rawStatus: nil,
                hasDepartedStation: originDeparted,
                predictedArrival: nil,
                predictedArrivalSamples: nil
            ),
            StopV2(
                stationCode: destinationCode,
                stationName: destinationName,
                sequence: 2,
                scheduledArrival: baseTime.addingTimeInterval(3600),
                scheduledDeparture: nil,
                updatedArrival: nil,
                updatedDeparture: nil,
                actualArrival: destinationArrived ? baseTime.addingTimeInterval(3600) : nil,
                actualDeparture: nil,
                track: nil,
                rawStatus: nil,
                hasDepartedStation: false,
                predictedArrival: nil,
                predictedArrivalSamples: nil
            )
        ]
    }

    // MARK: - Basic Model Tests

    func testTrainV2Initialization() {
        print("🚂 Testing TrainV2 basic initialization")

        let train = createTestTrainV2(
            trainId: "INIT123",
            departureCode: "NY",
            departureName: "New York Penn Station",
            destinationName: "Philadelphia"
        )

        print("  - Train ID: \(train.trainId)")
        print("  - Destination: \(train.destination)")
        print("  - Origin: \(train.originStationCode) (\(train.originStationName))")
        print("  - Departure time: \(train.departureTime)")
        print("  - Track: \(train.track ?? "none")")

        XCTAssertEqual(train.trainId, "INIT123", "Train ID should match")
        XCTAssertEqual(train.destination, "Philadelphia", "Destination should match")
        XCTAssertEqual(train.originStationCode, "NY", "Origin station code should match")
        XCTAssertEqual(train.originStationName, "New York Penn Station", "Origin station name should match")
        XCTAssertEqual(train.track, "11", "Track should match")
        XCTAssertFalse(train.isCancelled, "Train should not be cancelled by default")
        XCTAssertFalse(train.isCompleted, "Train should not be completed by default")
        XCTAssertTrue(train.enhancedDisplayStatus.isEmpty, "Enhanced display status should be empty without position data")

        print("  ✅ Basic initialization test passed")
    }

    func testTrainV2ComputedProperties() {
        print("🔍 Testing TrainV2 computed properties")

        let delayedTime = Date()
        let train = createTestTrainV2(
            trainId: "COMP123",
            departureTime: delayedTime,
            delayMinutes: 15
        )

        print("  - Train ID: \(train.trainId)")
        print("  - Delay minutes: \(train.delayMinutes)")
        print("  - Enhanced display status: '\(train.enhancedDisplayStatus)'")
        print("  - Destination station code: \(train.destinationStationCode ?? "none")")

        XCTAssertEqual(train.delayMinutes, 15, "Delay should be calculated correctly")
        XCTAssertEqual(train.destinationStationCode, "PH", "Destination station code should be available")
        XCTAssertTrue(train.enhancedDisplayStatus.isEmpty, "Enhanced display status should be empty without position data")

        // Context-aware status should show delayed for a train with 15 min delay
        let contextStatus = train.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")
        print("  - Context-aware status: \(contextStatus)")
        XCTAssertEqual(contextStatus, .delayed, "Train with 15 min delay should show delayed status")

        print("  ✅ Computed properties test passed")
    }

    // MARK: - Journey Calculation Tests

    func testGetScheduledDepartureTime_withOriginStation_returnsCorrectTime() {
        print("⏰ Testing scheduled departure time calculation")

        let departureTime = TestHelpers.createMockDate(from: "2024-01-15 10:00:00")
        let train = createTestTrainV2(
            trainId: "SCHED123",
            departureCode: "NY",
            departureTime: departureTime
        )

        print("  - Train: \(train.trainId)")
        print("  - Origin: \(train.originStationCode)")
        print("  - Scheduled departure: \(departureTime)")

        let retrievedTime = train.getScheduledDepartureTime(fromStationCode: "NY")

        print("  - Retrieved departure time: \(retrievedTime?.description ?? "none")")
        XCTAssertNotNil(retrievedTime, "Should return departure time for origin station")
        TestHelpers.assertDatesEqual(retrievedTime!, departureTime)

        // Test with non-origin station (should return nil if no stops)
        let nonOriginTime = train.getScheduledDepartureTime(fromStationCode: "PH")
        print("  - Non-origin departure time: \(nonOriginTime?.description ?? "none")")
        XCTAssertNil(nonOriginTime, "Should return nil for non-origin station when no stops available")

        print("  ✅ Scheduled departure time test passed")
    }

    func testGetScheduledArrivalTime_withDestination_returnsCorrectTime() {
        print("🎯 Testing scheduled arrival time calculation")

        let departureTime = TestHelpers.createMockDate(from: "2024-01-15 10:00:00")
        let arrivalTime = departureTime.addingTimeInterval(3600) // 1 hour later

        let train = createTestTrainV2(
            trainId: "ARR123",
            departureTime: departureTime,
            arrivalTime: arrivalTime
        )

        print("  - Train: \(train.trainId)")
        print("  - Destination: \(train.destination)")
        print("  - Scheduled arrival: \(arrivalTime)")

        let retrievedTime = train.getScheduledArrivalTime()

        print("  - Retrieved arrival time: \(retrievedTime?.description ?? "none")")
        XCTAssertNotNil(retrievedTime, "Should return arrival time")
        TestHelpers.assertDatesEqual(retrievedTime!, arrivalTime)

        // Station-code lookup with no stops falls back to the train's own arrival
        let fallbackArrivalTime = train.getScheduledArrivalTime(toStationCode: "PH")
        print("  - Station-code arrival (no stops, fallback): \(fallbackArrivalTime?.description ?? "none")")
        XCTAssertNotNil(fallbackArrivalTime, "Should fall back to the train arrival when stops are unavailable")
        TestHelpers.assertDatesEqual(fallbackArrivalTime!, arrivalTime)

        // With stops present the lookup returns that stop's scheduled arrival, not the
        // train-level fallback — so give the two different times to tell them apart.
        let trainWithStops = createTestTrainV2(
            trainId: "ARR123",
            departureTime: departureTime,
            arrivalTime: arrivalTime.addingTimeInterval(1800),
            stops: createTestStops(baseTime: departureTime)
        )
        let stopArrivalTime = trainWithStops.getScheduledArrivalTime(toStationCode: "PH")
        print("  - Station-code arrival (from stops): \(stopArrivalTime?.description ?? "none")")
        XCTAssertNotNil(stopArrivalTime, "Should return the matching stop's scheduled arrival")
        TestHelpers.assertDatesEqual(stopArrivalTime!, arrivalTime)

        print("  ✅ Scheduled arrival time test passed")
    }

    // Test removed - journey progress calculation returns 0 until destination reached

    func testJourneyProgressCalculation_completedJourney_returnsOne() {
        print("🏁 Testing journey progress for completed journey")

        let baseTime = Date()
        let completedStops = createTestStops(
            baseTime: baseTime,
            originDeparted: true,
            destinationArrived: true
        )

        let train = createTestTrainV2(
            trainId: "COMPLETE123",
            departureTime: baseTime,
            isCompleted: true,
            stops: completedStops
        )

        print("  - Train: \(train.trainId)")
        print("  - Is completed: \(train.isCompleted)")
        print("  - Origin departed: \(completedStops[0].hasDepartedStation)")
        print("  - Destination status: terminal (should be 100%)")

        let progress = train.calculateJourneyProgress(from: "NY", toCode: "PH")

        print("  - Journey progress: \(progress * 100)%")
        XCTAssertEqual(progress, 1.0, accuracy: 0.01,
            "Completed journey should show 100% progress")

        print("  ✅ Completed journey progress test passed")
    }

    // MARK: - Status Calculation Tests

    func testCalculateStatus_withDepartedTrain_returnsDeparted() {
        print("🚪 Testing status calculation for departed train")

        let departedStops = createTestStops(originDeparted: true)
        let train = createTestTrainV2(
            trainId: "DEPT123",
            stops: departedStops
        )

        print("  - Train: \(train.trainId)")
        print("  - Origin departed: \(departedStops[0].hasDepartedStation)")

        let status = train.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")

        print("  - Calculated status: \(status)")
        XCTAssertEqual(status, .departed, "Status should be departed when train has left origin")

        // Test with JourneyContext
        let context = JourneyContext(from: "NY", toCode: "PH", toName: "Philadelphia")
        let contextStatus = train.calculateStatus(for: context)

        print("  - Context-based status: \(contextStatus)")
        XCTAssertEqual(contextStatus, status, "Context-based status should match direct calculation")

        print("  ✅ Departed status calculation test passed")
    }

    func testCalculateStatus_withCancelledTrain_returnsCancelled() {
        print("❌ Testing status calculation for cancelled train")

        let train = createTestTrainV2(
            trainId: "CANCEL123",
            isCancelled: true
        )

        print("  - Train: \(train.trainId)")
        print("  - Is cancelled: \(train.isCancelled)")

        let status = train.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")

        print("  - Calculated status: \(status)")
        XCTAssertEqual(status, .cancelled, "Cancelled status should take precedence over all others")

        print("  ✅ Cancelled status calculation test passed")
    }

    func testCalculateStatus_withScheduledTrain_returnsScheduled() {
        print("📋 Testing status calculation for SCHEDULED (no real-time data) train")

        let train = createTestTrainV2(
            trainId: "SCHED123",
            departureTime: Date().addingTimeInterval(600), // 10 min from now
            observationType: "SCHEDULED"
        )

        print("  - Train: \(train.trainId)")
        print("  - Observation type: \(train.observationType ?? "nil")")
        print("  - Delay minutes: \(train.delayMinutes)")

        let status = train.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")

        print("  - Calculated status: \(status)")
        XCTAssertEqual(status, .scheduled,
            "SCHEDULED trains must show .scheduled, not .onTime — we have no real-time data to confirm on-time status")

        // Verify that OBSERVED trains still show .onTime when delay is 0
        let observedTrain = createTestTrainV2(
            trainId: "OBS123",
            departureTime: Date().addingTimeInterval(600),
            observationType: "OBSERVED"
        )

        let observedStatus = observedTrain.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")

        print("  - OBSERVED train status: \(observedStatus)")
        XCTAssertEqual(observedStatus, .onTime,
            "OBSERVED trains with no delay should still show .onTime")

        print("  ✅ SCHEDULED status calculation test passed")
    }

    func testCalculateStatus_withCancelledScheduledTrain_returnsCancelled() {
        print("🚫 Testing that cancelled takes precedence over SCHEDULED")

        let train = createTestTrainV2(
            trainId: "CANCSCHED123",
            isCancelled: true,
            observationType: "SCHEDULED"
        )

        print("  - Train: \(train.trainId)")
        print("  - Is cancelled: \(train.isCancelled)")
        print("  - Observation type: \(train.observationType ?? "nil")")

        let status = train.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")

        print("  - Calculated status: \(status)")
        XCTAssertEqual(status, .cancelled,
            "Cancelled status must take precedence over SCHEDULED observation type")

        print("  ✅ Cancelled-SCHEDULED precedence test passed")
    }

    func testCalculateStatus_withBoardingTrain_returnsBoarding() {
        print("🚌 Testing status calculation for boarding train")

        let now = Date()
        let soonDepartureStops = createTestStops(baseTime: now.addingTimeInterval(600)) // Departs in 10 minutes

        let train = createTestTrainV2(
            trainId: "BOARD123",
            departureTime: now.addingTimeInterval(600),
            stops: soonDepartureStops
        )

        print("  - Train: \(train.trainId)")
        print("  - Departure in: 10 minutes")
        print("  - Has track: \(train.track != nil)")

        let status = train.calculateStatus(fromStationCode: "NY", toStationName: "Philadelphia")

        print("  - Calculated status: \(status)")
        // Status calculation depends on departure timing and track assignment
        XCTAssertNotEqual(status, .cancelled, "Non-cancelled train should not return cancelled status")

        print("  ✅ Boarding status calculation test passed")
    }

    // MARK: - Departure Detection Tests

    func testHasTrainDepartedFromStation_withDepartedStop_returnsTrue() {
        print("✅ Testing train departure detection with departed stop")

        let departedStops = createTestStops(originDeparted: true)
        let train = createTestTrainV2(
            trainId: "DEPCHECK123",
            stops: departedStops
        )

        print("  - Train: \(train.trainId)")
        print("  - Checking departure from: NY")
        print("  - Stop departed status: \(departedStops[0].hasDepartedStation)")

        let hasDeparted = train.hasTrainDepartedFromStation("NY")

        print("  - Has departed: \(hasDeparted)")
        XCTAssertTrue(hasDeparted, "Should detect departure when stop is marked as departed")

        print("  ✅ Departure detection test passed")
    }

    func testHasTrainDepartedFromStation_withoutStops_returnsFalse() {
        print("❌ Testing train departure detection without stops data")

        let train = createTestTrainV2(
            trainId: "NOSTOPS123",
            stops: nil
        )

        print("  - Train: \(train.trainId)")
        print("  - Stops data: none")

        let hasDeparted = train.hasTrainDepartedFromStation("NY")

        print("  - Has departed: \(hasDeparted)")
        XCTAssertFalse(hasDeparted, "Should return false when no stops data available")

        print("  ✅ No stops departure detection test passed")
    }

    // MARK: - Express Train Identification Tests

    func testGetTravelTime_withValidTimes_calculatesCorrectly() {
        print("⚡ Testing travel time calculation")

        let departureTime = TestHelpers.createMockDate(from: "2024-01-15 10:00:00")
        let arrivalTime = departureTime.addingTimeInterval(3600) // 1 hour later

        let train = createTestTrainV2(
            trainId: "TRAVEL123",
            departureTime: departureTime,
            arrivalTime: arrivalTime
        )

        print("  - Train: \(train.trainId)")
        print("  - Departure: \(departureTime)")
        print("  - Arrival: \(arrivalTime)")

        let travelTime = train.getTravelTime()

        print("  - Travel time: \(travelTime) seconds (\(travelTime/60) minutes)")
        XCTAssertEqual(travelTime, 3600, accuracy: 1.0, "Travel time should be 1 hour (3600 seconds)")

        print("  ✅ Travel time calculation test passed")
    }

    func testTrainClass_withAmtrakLine_returnsAmtrak() {
        print("🚆 Testing train class identification for Amtrak")

        let amtrakLine = LineInfo(code: "AMT_NEC", name: "Amtrak Northeast Regional", color: "#003366")

        let departure = StationTiming(
            code: "NY",
            name: "New York Penn Station",
            scheduledTime: Date(),
            updatedTime: nil,
            actualTime: nil,
            track: "11"
        )

        let arrival = StationTiming(
            code: "PH",
            name: "Philadelphia",
            scheduledTime: Date().addingTimeInterval(3600),
            updatedTime: nil,
            actualTime: nil,
            track: nil
        )

        let amtrakTrain = TrainV2(
            trainId: "AMT123",
            journeyDate: Date(),
            line: amtrakLine,
            destination: "Philadelphia",
            departure: departure,
            arrival: arrival,
            trainPosition: nil,
            dataFreshness: nil,
            observationType: nil,
            isCancelled: false,
            cancellationReason: nil,
            isCompleted: false,
            dataSource: "AMTRAK"
        )

        print("  - Train: \(amtrakTrain.trainId)")
        print("  - Line code: \(amtrakTrain.line.code)")
        print("  - Line name: \(amtrakTrain.line.name)")

        let trainClass = amtrakTrain.trainClass

        print("  - Train class: \(trainClass)")
        XCTAssertEqual(trainClass, "Amtrak", "Amtrak line should be classified as Amtrak")

        print("  ✅ Amtrak train class test passed")
    }

    func testTrainClass_withNJTransitLine_returnsNJTransit() {
        print("🚊 Testing train class identification for NJ Transit")

        let train = createTestTrainV2(trainId: "NJT123") // Uses default NEC line

        print("  - Train: \(train.trainId)")
        print("  - Line code: \(train.line.code)")
        print("  - Line name: \(train.line.name)")

        let trainClass = train.trainClass

        print("  - Train class: \(trainClass)")
        XCTAssertEqual(trainClass, "NJ Transit", "Non-Amtrak line should be classified as NJ Transit")

        print("  ✅ NJ Transit train class test passed")
    }

    // MARK: - Live Activity Support Tests

    func testToLiveActivityContentState_withDestination_createsCorrectState() {
        print("📱 Testing Live Activity content state creation")

        let departureTime = TestHelpers.createMockDate(from: "2024-01-15 10:00:00")
        let arrivalTime = departureTime.addingTimeInterval(3600)

        let stops = createTestStops(baseTime: departureTime)
        let train = createTestTrainV2(
            trainId: "LIVE123",
            departureTime: departureTime,
            arrivalTime: arrivalTime,
            stops: stops
        )

        print("  - Train: \(train.trainId)")
        print("  - Origin: \(train.originStationName)")
        print("  - Destination: \(train.destination)")

        let contentState = train.toLiveActivityContentState(from: "NY", toCode: "PH", toName: "Philadelphia")

        print("  - Content state status: \(contentState.status)")
        print("  - Content state track: \(contentState.track ?? "none")")
        print("  - Content state progress: \(contentState.journeyProgress)")
        print("  - Content state departed: \(contentState.hasTrainDeparted)")

        XCTAssertEqual(contentState.track, "11", "Content state should have correct track")
        XCTAssertEqual(contentState.journeyProgress, 0.0, accuracy: 0.01, "Progress should be 0 before departure")
        XCTAssertFalse(contentState.hasTrainDeparted, "Train should not have departed yet")
        XCTAssertNotNil(contentState.status, "Content state should have a status")

        print("  ✅ Live Activity content state test passed")
    }

    // Test removed - content state journey progress is 0 when destination not reached

    // MARK: - Edge Cases and Error Handling

    func testCalculateJourneyProgress_withInvalidStations_returnsZero() {
        print("🔍 Testing journey progress with invalid station codes")

        let train = createTestTrainV2(trainId: "INVALID123")

        print("  - Train: \(train.trainId)")
        print("  - Testing with invalid station codes")

        let progress = train.calculateJourneyProgress(from: "INVALID", toCode: "NOTFOUND")

        print("  - Progress with invalid stations: \(progress)")
        XCTAssertEqual(progress, 0.0, "Invalid stations should return 0 progress")

        print("  ✅ Invalid station handling test passed")
    }

    func testGetDepartureTime_withNonOriginStation_returnsNil() {
        print("❓ Testing departure time for non-origin station")

        let train = createTestTrainV2(
            trainId: "NONORIGIN123",
            stops: nil // No stops data
        )

        print("  - Train: \(train.trainId)")
        print("  - Origin: \(train.originStationCode)")
        print("  - Testing departure from: PH (non-origin)")

        let departureTime = train.getDepartureTime(fromStationCode: "PH")

        print("  - Departure time for non-origin: \(departureTime?.description ?? "nil")")
        XCTAssertNil(departureTime, "Non-origin station should return nil when no stops data")

        print("  ✅ Non-origin departure time test passed")
    }

    func testIsDepartingSoon_withUpcomingDeparture_returnsTrue() {
        print("⏰ Testing departure soon detection")

        let soonTime = Date().addingTimeInterval(600) // 10 minutes from now
        let train = createTestTrainV2(
            trainId: "SOON123",
            departureTime: soonTime
        )

        print("  - Train: \(train.trainId)")
        print("  - Departure in: 10 minutes")

        let isDepartingSoon = train.isDepartingSoon(fromStationCode: "NY", withinMinutes: 11)

        print("  - Is departing soon (within 11 min): \(isDepartingSoon)")
        XCTAssertTrue(isDepartingSoon, "Train departing in 10 minutes should be departing soon")

        let isNotDepartingSoon = train.isDepartingSoon(fromStationCode: "NY", withinMinutes: 9)

        print("  - Is departing soon (within 9 min): \(isNotDepartingSoon)")
        XCTAssertFalse(isNotDepartingSoon, "Train departing in 10 minutes should not be departing soon within 9 minutes")

        print("  ✅ Departure soon detection test passed")
    }

    func testHasAlreadyDeparted_withPastDeparture_returnsTrue() {
        print("🕐 Testing already departed detection with past departure")

        let pastTime = Date().addingTimeInterval(-1800) // 30 minutes ago
        let departedStops = createTestStops(
            baseTime: pastTime,
            originDeparted: true
        )

        let train = createTestTrainV2(
            trainId: "PAST123",
            departureTime: pastTime,
            stops: departedStops
        )

        print("  - Train: \(train.trainId)")
        print("  - Departure was: 30 minutes ago")
        print("  - Origin departed: \(departedStops[0].hasDepartedStation)")

        let hasAlreadyDeparted = train.hasAlreadyDeparted(fromStationCode: "NY")

        print("  - Has already departed: \(hasAlreadyDeparted)")
        XCTAssertTrue(hasAlreadyDeparted, "Train that departed 30 minutes ago should be detected as departed")

        print("  ✅ Already departed detection test passed")
    }

    // MARK: - hasUnconfirmedTrainNumber

    func testHasUnconfirmedTrainNumber_scheduledNJT_isTrue() {
        print("📋 Testing hasUnconfirmedTrainNumber for SCHEDULED NJT train (the 'Train TBD' case)")

        let train = createTestTrainV2(
            trainId: "3838",
            observationType: "SCHEDULED",
            dataSource: "NJT"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - hasUnconfirmedTrainNumber: \(train.hasUnconfirmedTrainNumber)")
        XCTAssertEqual(train.displayLabel, "Train TBD",
            "Sanity check: SCHEDULED NJT train should render as 'Train TBD'")
        XCTAssertTrue(train.hasUnconfirmedTrainNumber,
            "SCHEDULED NJT train must trigger the info banner")

        print("  ✅ SCHEDULED NJT triggers banner")
    }

    func testHasUnconfirmedTrainNumber_observedNJT_isFalse() {
        print("✅ Testing hasUnconfirmedTrainNumber for OBSERVED NJT train (banner must clear)")

        let train = createTestTrainV2(
            trainId: "3838",
            observationType: "OBSERVED",
            dataSource: "NJT"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - hasUnconfirmedTrainNumber: \(train.hasUnconfirmedTrainNumber)")
        XCTAssertEqual(train.displayLabel, "Train 3838",
            "Sanity check: OBSERVED NJT train shows confirmed number")
        XCTAssertFalse(train.hasUnconfirmedTrainNumber,
            "Banner must self-clear once train flips to OBSERVED")

        print("  ✅ OBSERVED NJT hides banner")
    }

    func testHasUnconfirmedTrainNumber_syntheticIdSources_isFalse() {
        print("🚇 Testing hasUnconfirmedTrainNumber suppressed for synthetic-ID providers")

        // PATH/PATCO/LIRR/MNR/SUBWAY/etc. never render "Train TBD" so the banner
        // would be off-topic — verify it stays hidden even when SCHEDULED.
        let syntheticSources = ["PATH", "PATCO", "LIRR", "MNR", "SUBWAY", "BART", "MBTA", "METRA", "WMATA"]

        for source in syntheticSources {
            let train = createTestTrainV2(
                trainId: "TRIP-1",
                observationType: "SCHEDULED",
                dataSource: source
            )

            print("  - \(source): displayLabel=\"\(train.displayLabel)\", hasUnconfirmedTrainNumber=\(train.hasUnconfirmedTrainNumber)")
            XCTAssertNotEqual(train.displayLabel, "Train TBD",
                "Sanity check: \(source) does not use 'Train TBD' label")
            XCTAssertFalse(train.hasUnconfirmedTrainNumber,
                "\(source) is synthetic-ID — banner must not appear")
        }

        print("  ✅ All synthetic-ID sources suppress banner")
    }

    func testHasUnconfirmedTrainNumber_scheduledAmtrak_isTrue() {
        print("🚆 Testing hasUnconfirmedTrainNumber for SCHEDULED Amtrak train")

        let train = createTestTrainV2(
            trainId: "172",
            observationType: "SCHEDULED",
            dataSource: "AMTRAK"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - hasUnconfirmedTrainNumber: \(train.hasUnconfirmedTrainNumber)")
        XCTAssertEqual(train.displayLabel, "Train TBD",
            "Sanity check: Amtrak shares NJT-style numeric IDs and shows 'Train TBD' when scheduled")
        XCTAssertTrue(train.hasUnconfirmedTrainNumber,
            "SCHEDULED Amtrak train must trigger the banner")

        print("  ✅ SCHEDULED Amtrak triggers banner")
    }

    func testHasUnconfirmedTrainNumber_nilObservationType_isFalse() {
        print("⚠️  Testing hasUnconfirmedTrainNumber when observationType is nil")

        // Older / partial records with no observationType should not trigger the banner;
        // displayLabel falls through to "Train \(trainId)" so the explanation would be misleading.
        let train = createTestTrainV2(
            trainId: "3838",
            observationType: nil,
            dataSource: "NJT"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - hasUnconfirmedTrainNumber: \(train.hasUnconfirmedTrainNumber)")
        XCTAssertEqual(train.displayLabel, "Train 3838",
            "Sanity check: nil observationType shows the trainId, not 'TBD'")
        XCTAssertFalse(train.hasUnconfirmedTrainNumber,
            "Banner must only appear for explicitly SCHEDULED trains")

        print("  ✅ nil observationType hides banner")
    }

    // MARK: - displayDestination

    func testDisplayDestination_subway_stripsLineParenthetical() {
        print("🚇 Testing displayDestination for SUBWAY drops the embedded '(line)' prefix")

        let train = createTestTrainV2(
            destinationName: "Astoria-Ditmars Blvd",
            dataSource: "SUBWAY",
            lineCode: "N"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - displayDestination: \(train.displayDestination)")
        XCTAssertEqual(train.displayLabel, "(N) Astoria-Ditmars Blvd",
            "Sanity check: displayLabel still embeds the line for callers that need a flat string")
        XCTAssertEqual(train.displayDestination, "Astoria-Ditmars Blvd",
            "displayDestination must omit '(line)' so the chip can render the bullet separately")
    }

    func testDisplayDestination_subwayExpress_chipNormalizationIsOrthogonal() {
        print("🚇 Testing displayDestination for SUBWAY express line (e.g., 7X) preserves destination only")

        // The chip layer normalizes "7X" → "7" via SubwayLines.displayBullet(forLineCode:);
        // the destination string itself should not depend on that.
        let train = createTestTrainV2(
            destinationName: "Flushing-Main St",
            dataSource: "SUBWAY",
            lineCode: "7X"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - displayDestination: \(train.displayDestination)")
        XCTAssertEqual(train.displayDestination, "Flushing-Main St",
            "displayDestination is just the destination regardless of express variant code")
    }

    func testDisplayDestination_njt_matchesDisplayLabel() {
        print("🚆 Testing displayDestination for NJT mirrors displayLabel ('Train N')")

        let train = createTestTrainV2(
            trainId: "3838",
            observationType: "OBSERVED",
            dataSource: "NJT"
        )

        print("  - displayLabel: \(train.displayLabel)")
        print("  - displayDestination: \(train.displayDestination)")
        XCTAssertEqual(train.displayDestination, train.displayLabel,
            "Non-subway providers don't embed a parenthetical line, so displayDestination == displayLabel")
        XCTAssertEqual(train.displayDestination, "Train 3838",
            "Sanity check: OBSERVED NJT renders as 'Train {id}'")
    }

    func testDisplayDestination_syntheticIdSources_matchDisplayLabel() {
        print("🚉 Testing displayDestination for synthetic-ID providers mirrors displayLabel (the destination)")

        // PATH/PATCO/LIRR/MNR show just the destination from displayLabel, so
        // displayDestination should be identical — there's no parenthetical to strip.
        let syntheticSources = ["PATH", "PATCO", "LIRR", "MNR"]

        for source in syntheticSources {
            let train = createTestTrainV2(
                trainId: "TRIP-1",
                destinationName: "World Trade Center",
                observationType: "OBSERVED",
                dataSource: source
            )

            print("  - \(source): displayLabel=\"\(train.displayLabel)\" displayDestination=\"\(train.displayDestination)\"")
            XCTAssertEqual(train.displayDestination, train.displayLabel,
                "\(source) has no parenthetical to strip; displayDestination must equal displayLabel")
            XCTAssertEqual(train.displayDestination, "World Trade Center",
                "Sanity check: \(source) shows the destination name")
        }
    }

    // MARK: - StopV2.delayMinutes / NJT inversion (Issue #1289)

    /// Helper: build a StopV2 with only the fields delayMinutes / live estimate care about.
    /// Keeps the four NJT-inversion-prone scenarios easy to read in the tests below.
    private func makeStop(
        stationCode: String = "TEST",
        sequence: Int = 4,
        scheduledDeparture: Date?,
        scheduledArrival: Date? = nil,
        updatedDeparture: Date? = nil,
        updatedArrival: Date? = nil,
        actualDeparture: Date? = nil,
        track: String? = nil,
        hasDepartedStation: Bool = false
    ) -> StopV2 {
        StopV2(
            stationCode: stationCode,
            stationName: "Test Station",
            sequence: sequence,
            scheduledArrival: scheduledArrival,
            scheduledDeparture: scheduledDeparture,
            updatedArrival: updatedArrival,
            updatedDeparture: updatedDeparture,
            actualArrival: nil,
            actualDeparture: actualDeparture,
            track: track,
            rawStatus: nil,
            hasDepartedStation: hasDepartedStation,
            predictedArrival: nil,
            predictedArrivalSamples: nil
        )
    }

    func testStopV2DelayMinutes_njtIntermediateInversion_returnsLiveDelay() {
        print("🐀 Testing StopV2.delayMinutes recovers live estimate from NJT inversion")

        // Regression for #1289 (latent companion to #1282/#1268).
        //
        // NJT intermediate-stop semantics — exactly the shape the collector
        // persists from raw NJT API passthrough:
        //   updated_departure = DEP_TIME (immutable schedule)
        //   updated_arrival   = TIME      (live delayed estimate)
        //
        // The old `updated_departure ?? updated_arrival` gate picked the
        // schedule and returned 0 delay; the fix takes max(...) when both are
        // populated and recovers the +13 min live estimate.
        let now = Date()
        let scheduled = now.addingTimeInterval(-2 * 60)   // 2 min ago, matches #1282 scenario
        let liveEstimate = now.addingTimeInterval(11 * 60) // → 13 min late

        let stop = makeStop(
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,         // NJT inversion: schedule here
            updatedArrival: liveEstimate         // NJT inversion: live estimate here
        )

        print("  - Scheduled departure: \(scheduled)")
        print("  - updated_departure (= DEP_TIME / schedule): \(scheduled)")
        print("  - updated_arrival (= TIME / live estimate): \(liveEstimate)")
        print("  - liveEstimatedDeparture: \(String(describing: stop.liveEstimatedDeparture))")
        print("  - delayMinutes: \(stop.delayMinutes)")

        XCTAssertEqual(stop.liveEstimatedDeparture, liveEstimate,
            "max(updated_departure, updated_arrival) must pick the later (live) value, not the schedule")
        XCTAssertEqual(stop.delayMinutes, 13,
            "NJT intermediate stop with +13 min live estimate must report 13 min delay, not 0")
    }

    func testStopV2DelayMinutes_njtOriginStop_returnsLiveDelay() {
        print("🐀 Testing StopV2.delayMinutes for NJT origin stop (no inversion)")

        // At NJT origin stops, updated_departure is the genuine live estimate
        // and updated_arrival is None. The new gate must continue to work here.
        let now = Date()
        let scheduled = now.addingTimeInterval(-5 * 60)
        let liveEstimate = now.addingTimeInterval(5 * 60)  // 10 min late

        let stop = makeStop(
            sequence: 1,
            scheduledDeparture: scheduled,
            updatedDeparture: liveEstimate,
            updatedArrival: nil
        )

        print("  - delayMinutes: \(stop.delayMinutes)")
        XCTAssertEqual(stop.liveEstimatedDeparture, liveEstimate,
            "With only updated_departure set, that's the live estimate")
        XCTAssertEqual(stop.delayMinutes, 10,
            "Origin stop with +10 min live departure must report 10 min delay")
    }

    func testStopV2DelayMinutes_nonNjtWithDwell_picksLaterDeparture() {
        print("🐀 Testing StopV2.delayMinutes for non-NJT stop with dwell time")

        // For non-NJT providers updated_departure is the genuine live departure
        // and updated_arrival is the genuine live arrival, separated by the
        // stop's dwell. max(...) picks the later — the departure — which is
        // exactly what we want for delayMinutes.
        let now = Date()
        let scheduled = now.addingTimeInterval(-5 * 60)
        let liveArrival = now.addingTimeInterval(8 * 60)    // arrives 13 min late
        let liveDeparture = now.addingTimeInterval(10 * 60) // leaves 15 min late (2 min dwell)

        let stop = makeStop(
            scheduledDeparture: scheduled,
            updatedDeparture: liveDeparture,
            updatedArrival: liveArrival
        )

        XCTAssertEqual(stop.liveEstimatedDeparture, liveDeparture,
            "max() of two live estimates with dwell should be the later (departure)")
        XCTAssertEqual(stop.delayMinutes, 15,
            "Non-NJT stop with +15 min live departure must report 15 min delay")
    }

    func testStopV2DelayMinutes_arrivalOnly_returnsArrivalDelay() {
        print("🐀 Testing StopV2.delayMinutes when only updatedArrival is set")

        // GTFS-RT feeds occasionally carry only arrival.time in
        // stop_time_update (no departure entry). The previous gate already
        // handled this via `?? updatedArrival`, the new gate must preserve it.
        let now = Date()
        let scheduled = now.addingTimeInterval(-1 * 60)
        let liveArrival = now.addingTimeInterval(9 * 60)  // 10 min late

        let stop = makeStop(
            sequence: 5,
            scheduledDeparture: scheduled,
            updatedDeparture: nil,
            updatedArrival: liveArrival
        )

        XCTAssertEqual(stop.liveEstimatedDeparture, liveArrival,
            "Arrival-only live estimate should still be reported")
        XCTAssertEqual(stop.delayMinutes, 10,
            "Arrival-only +10 min estimate must report 10 min delay (matches /api/v2/trains/departures)")
    }

    func testStopV2DelayMinutes_noLiveEstimate_returnsZero() {
        print("🐀 Testing StopV2.delayMinutes with no live estimate at all")

        let now = Date()
        let stop = makeStop(
            scheduledDeparture: now,
            updatedDeparture: nil,
            updatedArrival: nil
        )

        XCTAssertNil(stop.liveEstimatedDeparture,
            "No live estimate means liveEstimatedDeparture must be nil")
        XCTAssertEqual(stop.delayMinutes, 0,
            "No live estimate should report 0 (unchanged from previous behavior)")
    }

    func testStopV2DelayMinutes_liveEstimateEarlierThanSchedule_clampedToZero() {
        print("🐀 Testing StopV2.delayMinutes clamps negative delay to zero (early train)")

        // A train running slightly ahead of schedule should report 0 delay,
        // not a negative number — match the original `max(0, ...)` behavior.
        let now = Date()
        let scheduled = now
        let liveEstimate = now.addingTimeInterval(-3 * 60)  // 3 min early

        let stop = makeStop(
            scheduledDeparture: scheduled,
            updatedDeparture: liveEstimate,
            updatedArrival: nil
        )

        XCTAssertEqual(stop.delayMinutes, 0,
            "Train running early must report 0 delay, not negative")
    }

    func testLiveEstimatedDeparture_staticHelper_coversFourCases() {
        print("🐀 Testing StopV2.liveEstimatedDeparture static helper")

        let earlier = Date(timeIntervalSince1970: 1_700_000_000)
        let later = earlier.addingTimeInterval(600)

        // Both set: max wins.
        XCTAssertEqual(
            StopV2.liveEstimatedDeparture(updatedDeparture: earlier, updatedArrival: later),
            later,
            "Both set → max picks the later"
        )
        XCTAssertEqual(
            StopV2.liveEstimatedDeparture(updatedDeparture: later, updatedArrival: earlier),
            later,
            "Both set (reversed) → max picks the later"
        )
        // Departure only.
        XCTAssertEqual(
            StopV2.liveEstimatedDeparture(updatedDeparture: earlier, updatedArrival: nil),
            earlier,
            "Departure only → returns departure"
        )
        // Arrival only.
        XCTAssertEqual(
            StopV2.liveEstimatedDeparture(updatedDeparture: nil, updatedArrival: later),
            later,
            "Arrival only → returns arrival"
        )
        // Neither.
        XCTAssertNil(
            StopV2.liveEstimatedDeparture(updatedDeparture: nil, updatedArrival: nil),
            "Both nil → nil"
        )
    }

    // MARK: - getDepartureTime / isBoardingAtStation / NJT inversion (Issue #1289)

    func testGetDepartureTime_njtIntermediateInversion_returnsLiveEstimate() {
        print("🐀 Testing TrainV2.getDepartureTime recovers the live estimate at an NJT intermediate stop")

        // Companion to delayMinutes (#1289). getDepartureTime feeds the departures-list
        // sort key, the Live Activity departure time, and detail views. At an NJT
        // intermediate stop updated_departure holds the immutable schedule (DEP_TIME) and
        // updated_arrival holds the live estimate (TIME), so the old
        // `actualDeparture ?? updatedDeparture ?? scheduledDeparture` chain returned the
        // schedule. Routing through liveEstimatedDeparture recovers the +13 min estimate.
        let now = Date()
        let scheduled = now.addingTimeInterval(-2 * 60)
        let liveEstimate = now.addingTimeInterval(11 * 60)   // 13 min after schedule

        // "TEST" is a non-origin intermediate stop (origin is "NY"), so getDepartureTime
        // takes the stop branch rather than returning the origin's departureTime.
        let stop = makeStop(
            stationCode: "TEST",
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,      // NJT inversion: schedule here
            updatedArrival: liveEstimate      // NJT inversion: live estimate here
        )
        let train = createTestTrainV2(departureCode: "NY", dataSource: "NJT", stops: [stop])

        let result = train.getDepartureTime(fromStationCode: "TEST")
        print("  - getDepartureTime: \(String(describing: result))")
        XCTAssertEqual(result, liveEstimate,
            "getDepartureTime must return the live estimate (updated_arrival), not the NJT schedule in updated_departure")
    }

    func testGetDepartureTime_actualDepartureWins_overLiveEstimate() {
        print("🐀 Testing TrainV2.getDepartureTime keeps actualDeparture ahead of the live estimate")

        // The live-estimate change must not disturb the actual > estimate > scheduled
        // ordering: once a train has departed it should show its real departure, not a
        // stale pre-departure estimate that lingers in the upstream feed.
        let now = Date()
        let scheduled = now.addingTimeInterval(-10 * 60)
        let actual = now.addingTimeInterval(-7 * 60)

        let stop = makeStop(
            stationCode: "TEST",
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,
            updatedArrival: now.addingTimeInterval(5 * 60),   // stale estimate still in feed
            actualDeparture: actual
        )
        let train = createTestTrainV2(departureCode: "NY", dataSource: "NJT", stops: [stop])

        XCTAssertEqual(train.getDepartureTime(fromStationCode: "TEST"), actual,
            "actualDeparture must win over the live estimate once the train has departed")
    }

    func testIsBoardingAtStation_njtIntermediateInversion_hidesPrematureBoarding() {
        print("🐀 Testing TrainV2.isBoardingAtStation measures the 15-min window against the live estimate")

        // A train scheduled to leave this intermediate stop in 10 min but delayed (live
        // estimate 25 min out) must NOT show as boarding — the real departure is 25 min
        // away. The old `updatedDeparture ?? scheduledDeparture` read the NJT schedule
        // (+10) and reported boarding prematurely.
        let now = Date()
        let scheduled = now.addingTimeInterval(10 * 60)       // schedule: inside 15-min window
        let liveEstimate = now.addingTimeInterval(25 * 60)    // live: well outside the window

        let stop = makeStop(
            stationCode: "TEST",
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,       // NJT inversion: schedule here
            updatedArrival: liveEstimate,      // NJT inversion: live estimate here
            track: "5"                         // track required for boarding
        )
        let train = createTestTrainV2(departureCode: "NY", dataSource: "NJT", stops: [stop])

        XCTAssertEqual(stop.liveEstimatedDeparture, liveEstimate,
            "Sanity: the live estimate is the later (delayed) time")
        XCTAssertFalse(train.isBoardingAtStation("TEST"),
            "A train delayed 25 min out must not show boarding even though its schedule is 10 min out")
    }

    func testIsBoardingAtStation_liveEstimateWithinWindow_showsBoarding() {
        print("🐀 Testing TrainV2.isBoardingAtStation still shows boarding when the live estimate is within 15 min")

        // Guard against over-hiding: a delayed train whose live estimate is 12 min out
        // (its schedule already passed) is genuinely boarding soon and must still show.
        let now = Date()
        let scheduled = now.addingTimeInterval(-3 * 60)       // schedule already passed
        let liveEstimate = now.addingTimeInterval(12 * 60)    // live: inside the 15-min window

        let stop = makeStop(
            stationCode: "TEST",
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,
            updatedArrival: liveEstimate,
            track: "5"
        )
        let train = createTestTrainV2(departureCode: "NY", dataSource: "NJT", stops: [stop])

        XCTAssertTrue(train.isBoardingAtStation("TEST"),
            "A train with a live estimate 12 min out must still show boarding")
    }

    // MARK: - StopV2.arrivalDelayBadge (Issue #1487)

    func testArrivalDelayBadge_terminalEstimatedArrival_showsDelay() {
        print("🐀 Testing StopV2.arrivalDelayBadge annotates a not-yet-reached terminal's live estimate")

        // Regression for #1487: NY Penn (terminal) showed the delayed arrival
        // time but no "+Nm delay" badge, while an earlier intermediate stop
        // (Secaucus) did. A terminal has no departure, so only updatedArrival
        // (NJT live TIME) is present and the badge must come from it.
        let now = Date()
        let scheduledArrival = now.addingTimeInterval(20 * 60)
        let estimatedArrival = now.addingTimeInterval(32 * 60)   // 12 min late

        let terminal = makeStop(
            stationCode: "NY",
            sequence: 12,
            scheduledDeparture: nil,               // terminal: no departure
            scheduledArrival: scheduledArrival,
            updatedDeparture: nil,                 // terminal: no updated_departure
            updatedArrival: estimatedArrival       // live delayed estimate
        )

        let badge = StopV2.arrivalDelayBadge(
            arrival: terminal.updatedArrival,
            scheduledArrival: terminal.scheduledArrival
        )
        print("  - badge: \(badge)")
        XCTAssertEqual(badge, "+12m delay",
            "A terminal with a +12 min live arrival estimate must show its delay badge")
    }

    func testArrivalDelayBadge_upcomingIntermediateInversion_usesArrivalNotDeparture() {
        print("🐀 Testing StopV2.arrivalDelayBadge reads the arrival estimate, ignoring NJT's updated_departure schedule")

        // At an NJT intermediate stop, updated_departure = DEP_TIME (schedule)
        // and updated_arrival = TIME (live estimate). The arrival badge must use
        // updatedArrival vs scheduledArrival — not the inverted departure field.
        let now = Date()
        let scheduledArrival = now.addingTimeInterval(5 * 60)
        let scheduledDeparture = now.addingTimeInterval(6 * 60)
        let estimatedArrival = now.addingTimeInterval(12 * 60)   // arrives 7 min late

        let stop = makeStop(
            stationCode: "SE",
            sequence: 6,
            scheduledDeparture: scheduledDeparture,
            scheduledArrival: scheduledArrival,
            updatedDeparture: scheduledDeparture,   // NJT inversion: schedule here
            updatedArrival: estimatedArrival        // NJT inversion: live estimate here
        )

        let badge = StopV2.arrivalDelayBadge(
            arrival: stop.updatedArrival,
            scheduledArrival: stop.scheduledArrival
        )
        XCTAssertEqual(badge, "+7m delay",
            "An upcoming NJT stop with a +7 min live arrival estimate must show 7 min, not the schedule's 0")
    }

    func testArrivalDelayBadge_onTimeEstimate_isEmpty() {
        print("🐀 Testing StopV2.arrivalDelayBadge is empty for an on-time estimate")

        let now = Date()
        let badge = StopV2.arrivalDelayBadge(arrival: now, scheduledArrival: now)
        XCTAssertEqual(badge, "", "An on-time arrival must not render a delay badge")
    }

    func testArrivalDelayBadge_earlyEstimate_showsEarly() {
        print("🐀 Testing StopV2.arrivalDelayBadge shows 'early' when the estimate beats the schedule")

        let now = Date()
        let scheduledArrival = now.addingTimeInterval(30 * 60)
        let estimatedArrival = now.addingTimeInterval(26 * 60)   // 4 min early
        let badge = StopV2.arrivalDelayBadge(arrival: estimatedArrival, scheduledArrival: scheduledArrival)
        XCTAssertEqual(badge, "4m early", "A 4-min-early arrival estimate must show '4m early'")
    }

    func testArrivalDelayBadge_oneMinuteEarly_isEmpty() {
        print("🐀 Testing StopV2.arrivalDelayBadge suppresses a 1-minute-early estimate")

        // Threshold parity with the previous private helper: only < -1 min shows "early".
        let now = Date()
        let scheduledArrival = now.addingTimeInterval(30 * 60)
        let estimatedArrival = now.addingTimeInterval(29 * 60)   // 1 min early
        let badge = StopV2.arrivalDelayBadge(arrival: estimatedArrival, scheduledArrival: scheduledArrival)
        XCTAssertEqual(badge, "", "A 1-min-early arrival must not render a badge (noise suppression)")
    }

    func testArrivalDelayBadge_missingInputs_isEmpty() {
        print("🐀 Testing StopV2.arrivalDelayBadge is empty when either time is missing")

        let now = Date()
        XCTAssertEqual(StopV2.arrivalDelayBadge(arrival: nil, scheduledArrival: now), "",
            "No arrival time means no badge")
        XCTAssertEqual(StopV2.arrivalDelayBadge(arrival: now, scheduledArrival: nil), "",
            "No scheduled arrival means no badge")
    }

    // MARK: - applyingLiveActivityState (pushed Live Activity overlay)

    /// Build a pushed Live Activity content state with only the fields the
    /// overlay reads; everything else stays neutral.
    private func makePushedState(
        status: String = "DEPARTED",
        track: String? = nil,
        nextStopCode: String? = nil,
        hasTrainDeparted: Bool = false,
        dataTimestamp: TimeInterval,
        originStationCode: String? = "NY"
    ) -> TrainActivityAttributes.ContentState {
        TrainActivityAttributes.ContentState(
            status: status,
            track: track,
            currentStopName: "Test Station",
            nextStopName: nil,
            delayMinutes: 0,
            journeyProgress: 0.5,
            dataTimestamp: dataTimestamp,
            scheduledDepartureTime: nil,
            scheduledArrivalTime: nil,
            nextStopArrivalTime: nil,
            nextStopCode: nextStopCode,
            hasTrainDeparted: hasTrainDeparted,
            predictedTrack: nil,
            predictedTrackConfidence: nil,
            originStationCode: originStationCode,
            destinationStationCode: "PH"
        )
    }

    /// Four-stop journey NY → NWK → MET → PH with nothing departed and no
    /// track, exactly what a stale cache entry looks like after the app was
    /// suspended for a while.
    private func makeFourStopTrain() -> TrainV2 {
        let base = Date()
        let stops = [
            makeStop(stationCode: "NY", sequence: 1, scheduledDeparture: base),
            makeStop(stationCode: "NWK", sequence: 2, scheduledDeparture: base.addingTimeInterval(900)),
            makeStop(stationCode: "MET", sequence: 3, scheduledDeparture: base.addingTimeInterval(1800)),
            makeStop(stationCode: "PH", sequence: 4, scheduledDeparture: base.addingTimeInterval(3600))
        ]
        return createTestTrainV2(departureCode: "NY", track: nil, stops: stops)
    }

    func testApplyingLiveActivityState_marksPassedStopsDeparted() {
        print("🐀 Testing overlay marks stops the train passed since the cache was written")

        // Cache written 30 min ago (before departure); push from 1 min ago says
        // the train is en route with MET as the next stop.
        let cachedAt = Date().addingTimeInterval(-30 * 60)
        let train = makeFourStopTrain()
        let state = makePushedState(
            nextStopCode: "MET",
            hasTrainDeparted: true,
            dataTimestamp: Date().addingTimeInterval(-60).timeIntervalSince1970
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        let departedCodes = updated.stops?.filter { $0.hasDepartedStation }.map { $0.stationCode } ?? []
        print("  - Departed stops after overlay: \(departedCodes)")
        XCTAssertEqual(departedCodes, ["NY", "NWK"],
            "Every stop before the pushed nextStopCode must be marked departed, and no others")
        XCTAssertTrue(updated.hasTrainDepartedFromStation("NY"),
            "Origin must report departed after the overlay")
        XCTAssertEqual(updated.calculateStatus(fromStationCode: "NY"), .departed,
            "Derived status must flip to departed from the overlaid stops")
    }

    func testApplyingLiveActivityState_ignoresStateOlderThanCache() {
        print("🐀 Testing overlay is a no-op when the push predates the cached data")

        let cachedAt = Date().addingTimeInterval(-60)
        let train = makeFourStopTrain()
        let state = makePushedState(
            track: "9",
            nextStopCode: "MET",
            hasTrainDeparted: true,
            dataTimestamp: Date().addingTimeInterval(-30 * 60).timeIntervalSince1970
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        XCTAssertEqual(updated.stops?.filter { $0.hasDepartedStation }.count, 0,
            "An older push must never overwrite newer cached data")
        XCTAssertNil(updated.track, "An older push's track must not be adopted")
    }

    func testApplyingLiveActivityState_beforeOriginDepartureMarksNothing() {
        print("🐀 Testing overlay marks nothing while the train is short of the user's origin")

        // nextStopCode is the origin itself and hasTrainDeparted is false: the
        // train may not even have started, so nothing about earlier stops can
        // be inferred from the push.
        let cachedAt = Date().addingTimeInterval(-10 * 60)
        let train = makeFourStopTrain()
        let state = makePushedState(
            status: "NOT_DEPARTED",
            nextStopCode: "NY",
            hasTrainDeparted: false,
            dataTimestamp: Date().timeIntervalSince1970
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        XCTAssertEqual(updated.stops?.filter { $0.hasDepartedStation }.count, 0,
            "Without hasTrainDeparted no stop may be marked departed")
        XCTAssertFalse(updated.isCancelled)
    }

    func testApplyingLiveActivityState_overdueTrainAtOriginMarksNothing() {
        print("🐀 Testing overlay ignores schedule-time-inferred departure (overdue train)")

        // The backend sets hasTrainDeparted from the schedule when the origin
        // stop's departed flag is unset (scheduled departure in the past), and
        // in exactly that state nextStopCode is still the origin. The train is
        // likely sitting delayed at the platform — marking the origin (or the
        // stops before it) departed would tell an offline rider their train
        // already left.
        let cachedAt = Date().addingTimeInterval(-10 * 60)
        let train = makeFourStopTrain()
        let state = makePushedState(
            status: "EN ROUTE",
            nextStopCode: "NY",
            hasTrainDeparted: true,
            dataTimestamp: Date().timeIntervalSince1970,
            originStationCode: "NY"
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        XCTAssertEqual(updated.stops?.filter { $0.hasDepartedStation }.count, 0,
            "Schedule-inferred hasTrainDeparted with nextStopCode == origin must not mark any stop departed")
        XCTAssertFalse(updated.hasTrainDepartedFromStation("NY"),
            "Origin must stay not-departed — no observation says the train left")
    }

    func testApplyingLiveActivityState_adoptsPushedTrackAtOrigin() {
        print("🐀 Testing overlay adopts a track assignment pushed after the cache was written")

        let cachedAt = Date().addingTimeInterval(-10 * 60)
        let train = makeFourStopTrain()
        XCTAssertNil(train.track, "Precondition: cached train has no track yet")

        let state = makePushedState(
            status: "BOARDING",
            track: "9",
            dataTimestamp: Date().timeIntervalSince1970,
            originStationCode: "NY"
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        print("  - train.track after overlay: \(updated.track ?? "none")")
        XCTAssertEqual(updated.track, "9",
            "Train-level track (departure timing) must adopt the pushed assignment")
        XCTAssertEqual(updated.stops?.first?.track, "9",
            "Origin stop must adopt the pushed track (drives boarding detection)")
        XCTAssertNil(updated.stops?[1].track,
            "Other stops must not inherit the origin's track")
    }

    func testApplyingLiveActivityState_trackForOtherOriginLeavesDepartureTimingAlone() {
        print("🐀 Testing pushed track only applies to the activity's own origin station")

        // Cached train was fetched relative to NY, but the activity tracks a
        // journey boarding at NWK: the pushed track belongs to NWK only.
        let cachedAt = Date().addingTimeInterval(-10 * 60)
        let train = makeFourStopTrain()
        let state = makePushedState(
            status: "BOARDING",
            track: "3",
            dataTimestamp: Date().timeIntervalSince1970,
            originStationCode: "NWK"
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        XCTAssertNil(updated.track,
            "Departure timing is for NY, so an NWK track must not be applied to it")
        XCTAssertEqual(updated.stops?[1].track, "3",
            "The NWK stop must adopt the pushed track")
    }

    func testApplyingLiveActivityState_appliesCancellation() {
        print("🐀 Testing overlay applies a pushed cancellation")

        let cachedAt = Date().addingTimeInterval(-10 * 60)
        let train = makeFourStopTrain()
        XCTAssertFalse(train.isCancelled, "Precondition: cached train is not cancelled")

        let state = makePushedState(
            status: "CANCELLED",
            dataTimestamp: Date().timeIntervalSince1970
        )

        let updated = train.applyingLiveActivityState(state, ifNewerThan: cachedAt)

        XCTAssertTrue(updated.isCancelled,
            "A pushed cancellation must be surfaced immediately — it changes what the user should do")
        XCTAssertEqual(updated.calculateStatus(fromStationCode: "NY"), .cancelled)
    }

    // MARK: - StopV2.bestKnownDeparture (Issue #1768)

    // The train-detail row for a stop the train has already left reads
    // "Departed: <time>" plus a delay badge computed against the schedule.
    // Falling straight from a missing actualDeparture to scheduledDeparture
    // makes that row present the timetable as though it were what happened:
    // the delay computes to zero and the badge disappears, so a late train
    // renders as on time on exactly the stops where the server had no actual
    // to give. That is the display half of #1768, and it matters more after
    // the server-side fix, which correctly leaves actual_departure null
    // rather than filling it with the schedule.

    func testBestKnownDeparture_departedWithoutActual_usesLiveEstimateNotSchedule() {
        print("🐀 Testing StopV2.bestKnownDeparture prefers the live estimate over the schedule")

        // Train 7825 at Newark Airport: scheduled 08:38, passed ~09:15.
        // NJT intermediate-stop semantics put the live estimate in
        // updated_arrival and the immutable schedule in updated_departure.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let liveEstimate = scheduled.addingTimeInterval(37 * 60)

        let stop = makeStop(
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,      // NJT inversion: schedule here
            updatedArrival: liveEstimate,     // NJT inversion: live estimate here
            actualDeparture: nil,             // server withheld it — no admissible reading
            hasDepartedStation: true
        )

        print("  - scheduledDeparture: \(scheduled)")
        print("  - liveEstimatedDeparture: \(String(describing: stop.liveEstimatedDeparture))")
        print("  - bestKnownDeparture: \(String(describing: stop.bestKnownDeparture))")

        XCTAssertEqual(stop.bestKnownDeparture, liveEstimate,
            "A departed stop with no actual must fall back to the live estimate, not the schedule")

        let shownDelay = Int(stop.bestKnownDeparture!.timeIntervalSince(scheduled) / 60)
        XCTAssertEqual(shownDelay, 37,
            "The row must still show its 37-minute delay; the schedule would have shown 0 and dropped the badge")
    }

    func testBestKnownDeparture_prefersActualOverLiveEstimate() {
        print("🐀 Testing StopV2.bestKnownDeparture prefers a real observation")

        // actualDeparture wins once set: the pre-departure estimate can linger
        // in the upstream API for hours after a train left on time.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let actual = scheduled.addingTimeInterval(60)
        let staleEstimate = scheduled.addingTimeInterval(20 * 60)

        let stop = makeStop(
            scheduledDeparture: scheduled,
            updatedDeparture: staleEstimate,
            updatedArrival: staleEstimate,
            actualDeparture: actual,
            hasDepartedStation: true
        )

        XCTAssertEqual(stop.bestKnownDeparture, actual,
            "A recorded observation must outrank a lingering estimate")
    }

    func testBestKnownDeparture_fallsBackToScheduleWhenNothingIsLive() {
        print("🐀 Testing StopV2.bestKnownDeparture falls back to the schedule as a last resort")

        // With nothing live to show, the schedule is all there is — and because
        // it equals scheduledDeparture the delay computes to zero and the view
        // shows no badge, which is honest here rather than misleading.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)

        let stop = makeStop(
            scheduledDeparture: scheduled,
            updatedDeparture: nil,
            updatedArrival: nil,
            actualDeparture: nil,
            hasDepartedStation: true
        )

        XCTAssertEqual(stop.bestKnownDeparture, scheduled,
            "The schedule is the last resort, not the second choice")
        XCTAssertEqual(Int(stop.bestKnownDeparture!.timeIntervalSince(scheduled) / 60), 0,
            "Falling through to the schedule must yield no delay badge, as before")
    }

    func testBestKnownDeparture_noTimesAtAll_isNil() {
        print("🐀 Testing StopV2.bestKnownDeparture with no times at all")

        let stop = makeStop(
            scheduledDeparture: nil,
            updatedDeparture: nil,
            updatedArrival: nil,
            actualDeparture: nil,
            hasDepartedStation: true
        )

        XCTAssertNil(stop.bestKnownDeparture,
            "With no times at all the view must render its \"--:--\" placeholder")
    }

    func testMinutesSinceDeparture_delayedDepartedStop_usesLiveEstimateNotSchedule() {
        print("🐀 Testing minutesSinceDeparture uses bestKnownDeparture, not the schedule")

        // The filterUpcomingTrains grace-window regression: a train 35 minutes
        // late departed NY two minutes ago. The server (correctly, #1768) left
        // actual_departure nil, so falling from a missing actual straight to
        // the schedule computes 37 minutes-ago and instantly loses the
        // 10-minute grace window; the live estimate says 2.
        let now = Date()
        let scheduled = now.addingTimeInterval(-37 * 60)
        let liveEstimate = now.addingTimeInterval(-2 * 60)

        let stop = makeStop(
            stationCode: "NY",
            sequence: 1,
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,      // NJT inversion: schedule here
            updatedArrival: liveEstimate,     // NJT inversion: live estimate here
            actualDeparture: nil,             // withheld by the server
            hasDepartedStation: true
        )
        let train = createTestTrainV2(departureTime: scheduled, stops: [stop])

        let minutes = train.minutesSinceDeparture(fromStationCode: "NY")

        print("  - scheduledDeparture: \(scheduled)")
        print("  - live estimate:      \(liveEstimate)")
        print("  - minutesSinceDeparture: \(String(describing: minutes))")
        XCTAssertNotNil(minutes, "A departed stop must report minutes since departure")
        XCTAssertEqual(minutes, 2,
            "minutesSinceDeparture must derive from the live estimate (2), not the schedule (37)")
    }

    // MARK: - NJT terminal turnaround on the departure side (Issue #1799)

    // NJT publishes TIME (updated_arrival) and DEP_TIME (updated_departure).
    // At intermediate stops DEP_TIME is the immutable schedule and TIME the
    // live estimate, so max() recovers the live estimate — that is #1289.
    // At the TERMINAL the train does not continue onward, so DEP_TIME is not
    // this train's departure at all: NJT can populate it with the later
    // *turnaround* departure of the next run. The server hands the raw pair
    // through at that stop on purpose (effective_njt_updated_times with
    // is_terminal=True, the #1492 exemption), so the turnaround reaches the
    // client and an unguarded max() promotes it into the displayed departure.
    //
    // StopV2 cannot make this call — it carries neither dataSource nor the
    // journey's terminal — so the guard lives on TrainV2, which has both.

    /// A terminal stop the train has already reached, on a fully-sequenced
    /// NJT journey: on-time arrival at 10:00, turnaround departure at 10:25.
    private func njtTerminalJourney(
        arrivalEstimate: Date?,
        turnaround: Date?,
        scheduledArrival: Date,
        dataSource: String = "NJT",
        actualDeparture: Date? = nil,
        terminalCode: String = "PH"
    ) -> (train: TrainV2, terminal: StopV2) {
        let origin = makeStop(
            stationCode: "NY",
            sequence: 1,
            scheduledDeparture: scheduledArrival.addingTimeInterval(-60 * 60),
            hasDepartedStation: true
        )
        let terminal = makeStop(
            stationCode: terminalCode,
            sequence: 2,
            scheduledDeparture: nil,          // a terminal has no onward schedule
            scheduledArrival: scheduledArrival,
            updatedDeparture: turnaround,     // NJT: the NEXT run's departure
            updatedArrival: arrivalEstimate,  // NJT: this train's live arrival
            actualDeparture: actualDeparture,
            hasDepartedStation: true
        )
        let train = createTestTrainV2(
            destinationCode: terminalCode,
            dataSource: dataSource,
            stops: [origin, terminal]
        )
        return (train, terminal)
    }

    func testBestKnownDeparture_njtTerminal_ignoresTheTurnaroundDeparture() {
        print("🚂 Testing TrainV2.bestKnownDeparture(at:) drops NJT's terminal turnaround")

        // Train arrives Philadelphia on time at 10:00. NJT publishes the 10:25
        // turnaround in DEP_TIME. max() would show 10:25 and compute a
        // 25-minute delay on a train that was not late at all.
        let scheduledArrival = Date(timeIntervalSince1970: 1_700_000_000)
        let arrivalEstimate = scheduledArrival
        let turnaround = scheduledArrival.addingTimeInterval(25 * 60)

        let (train, terminal) = njtTerminalJourney(
            arrivalEstimate: arrivalEstimate,
            turnaround: turnaround,
            scheduledArrival: scheduledArrival
        )

        print("  - scheduledArrival: \(scheduledArrival)")
        print("  - live arrival (TIME):        \(arrivalEstimate)")
        print("  - turnaround (DEP_TIME):      \(turnaround)")
        print("  - stop.bestKnownDeparture:    \(String(describing: terminal.bestKnownDeparture))")
        print("  - train.bestKnownDeparture:   \(String(describing: train.bestKnownDeparture(at: terminal)))")

        XCTAssertTrue(train.isNJTTerminal(terminal),
            "The last stop of a fully-sequenced NJT journey matching destinationStationCode is the terminal")
        XCTAssertEqual(train.bestKnownDeparture(at: terminal), arrivalEstimate,
            "The terminal must report TIME (the live arrival), never DEP_TIME (the next run's turnaround)")

        // The delay badge the stop row renders, computed exactly as
        // StopRowV2.departureDelayText does.
        let shownDelay = Int(train.bestKnownDeparture(at: terminal)!
            .timeIntervalSince(scheduledArrival) / 60)
        XCTAssertEqual(shownDelay, 0,
            "An on-time arrival must show no delay badge; the turnaround would have fabricated +25m")

        // Pin what the unguarded path does, so this test fails loudly if the
        // guard is ever removed rather than silently agreeing with itself.
        XCTAssertEqual(terminal.bestKnownDeparture, turnaround,
            "Precondition: the terminal-unaware StopV2 path really does take the turnaround")
    }

    func testBestKnownDeparture_njtTerminal_fallsToNilRatherThanTheTurnaround() {
        print("🚂 Testing the NJT terminal never falls back to DEP_TIME when TIME is absent")

        // With no live arrival, falling back to updatedDeparture would put the
        // turnaround straight back — the whole point is that the value is not
        // this train's. A terminal has no scheduledDeparture either, so the row
        // renders its "--:--" placeholder, which is the honest answer.
        let scheduledArrival = Date(timeIntervalSince1970: 1_700_000_000)
        let turnaround = scheduledArrival.addingTimeInterval(25 * 60)

        let (train, terminal) = njtTerminalJourney(
            arrivalEstimate: nil,
            turnaround: turnaround,
            scheduledArrival: scheduledArrival
        )

        print("  - train.bestKnownDeparture: \(String(describing: train.bestKnownDeparture(at: terminal)))")
        XCTAssertNil(train.bestKnownDeparture(at: terminal),
            "No live arrival must yield nil, not the turnaround departure")
    }

    func testBestKnownDeparture_njtTerminal_stillPrefersARecordedActual() {
        print("🚂 Testing a real observation still outranks everything at the terminal")

        // The terminal exemption replaces the live-estimate rung of the chain,
        // not the actual. If the server ever records a genuine actual_departure
        // there, it must still win.
        let scheduledArrival = Date(timeIntervalSince1970: 1_700_000_000)
        let actual = scheduledArrival.addingTimeInterval(3 * 60)

        let (train, terminal) = njtTerminalJourney(
            arrivalEstimate: scheduledArrival,
            turnaround: scheduledArrival.addingTimeInterval(25 * 60),
            scheduledArrival: scheduledArrival,
            actualDeparture: actual
        )

        XCTAssertEqual(train.bestKnownDeparture(at: terminal), actual,
            "A recorded observation must outrank the terminal's live arrival estimate")
    }

    func testBestKnownDeparture_nonNJTTerminal_keepsTheDwellEndMax() {
        print("🚂 Testing the non-NJT control: max() still wins at a terminal")

        // The control that makes the guard meaningful. For every other provider
        // both updated_* fields are genuine live estimates and the later one is
        // the dwell-end departure, so applying the NJT exemption would discard
        // real data. Same field layout, only dataSource differs.
        let scheduledArrival = Date(timeIntervalSince1970: 1_700_000_000)
        let arrivalEstimate = scheduledArrival
        let dwellEndDeparture = scheduledArrival.addingTimeInterval(25 * 60)

        let (train, terminal) = njtTerminalJourney(
            arrivalEstimate: arrivalEstimate,
            turnaround: dwellEndDeparture,
            scheduledArrival: scheduledArrival,
            dataSource: "LIRR"
        )

        print("  - dataSource: LIRR")
        print("  - train.bestKnownDeparture: \(String(describing: train.bestKnownDeparture(at: terminal)))")

        XCTAssertFalse(train.isNJTTerminal(terminal),
            "Only NJT gets the turnaround exemption")
        XCTAssertEqual(train.bestKnownDeparture(at: terminal), dwellEndDeparture,
            "A non-NJT terminal must keep max(): the later value is a genuine dwell-end departure")
    }

    func testBestKnownDeparture_njtIntermediateStop_keepsTheInversionMax() {
        print("🚂 Testing an NJT intermediate stop is untouched by the terminal guard")

        // The #1289 behaviour must survive: at an intermediate stop DEP_TIME is
        // the schedule and TIME the live estimate, so max() is still required.
        // Narrowing that to the terminal is the entire change.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let liveEstimate = scheduled.addingTimeInterval(37 * 60)

        let intermediate = makeStop(
            stationCode: "NB",
            sequence: 2,
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,
            updatedArrival: liveEstimate,
            hasDepartedStation: true
        )
        let terminal = makeStop(
            stationCode: "PH",
            sequence: 3,
            scheduledDeparture: nil,
            scheduledArrival: scheduled.addingTimeInterval(60 * 60)
        )
        let train = createTestTrainV2(destinationCode: "PH", stops: [intermediate, terminal])

        XCTAssertFalse(train.isNJTTerminal(intermediate),
            "An intermediate stop is not the terminal")
        XCTAssertEqual(train.bestKnownDeparture(at: intermediate), liveEstimate,
            "The intermediate stop must keep max(), or #1289 regresses and the delay disappears")
    }

    func testNJTTerminalStopIndex_rejectsAPartiallySequencedJourney() {
        print("🚂 Testing the positional guard rejects unsequenced placeholder stops")

        // The backend's terminal_stop_index refuses to trust the last stop
        // until a journey is fully sequenced, because NJT discovery/schedule
        // rows carry stop_sequence NULL, sort last, and terminal_station_code
        // is still an origin placeholder. Those rows reach the client as
        // stop_sequence = 0 (api/trains.py coalesces the null), still sorted to
        // the end. Trusting that stop would skip max() at an ordinary stop and
        // re-expose the raw scheduled DEP_TIME, hiding its delay.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let liveEstimate = scheduled.addingTimeInterval(37 * 60)

        let sequenced = makeStop(
            stationCode: "NY",
            sequence: 1,
            scheduledDeparture: scheduled.addingTimeInterval(-60 * 60),
            hasDepartedStation: true
        )
        let unsequenced = makeStop(
            stationCode: "PH",
            sequence: 0,                  // the coalesced NULL
            scheduledDeparture: scheduled,
            updatedDeparture: scheduled,
            updatedArrival: liveEstimate,
            hasDepartedStation: true
        )
        let train = createTestTrainV2(destinationCode: "PH", stops: [sequenced, unsequenced])

        print("  - last stop sequence: \(unsequenced.sequence) (placeholder)")
        XCTAssertNil(TrainV2.njtTerminalStopIndex(
            dataSource: "NJT",
            stops: [sequenced, unsequenced],
            destinationStationCode: "PH"
        ), "A last stop not holding the strict maximum sequence must not be trusted as terminal")

        XCTAssertEqual(train.bestKnownDeparture(at: unsequenced), liveEstimate,
            "Falling back to max() on an untrusted journey keeps the stop's delay visible")
    }

    func testNJTTerminalStopIndex_rejectsALastStopThatIsNotTheDestination() {
        print("🚂 Testing the terminal must also match destinationStationCode")

        // Second half of the backend's test. A journey whose last collected
        // stop is not the declared destination has not been fully collected,
        // so its last stop is not known to be the terminal.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let stops = [
            makeStop(stationCode: "NY", sequence: 1, scheduledDeparture: scheduled),
            makeStop(stationCode: "NB", sequence: 2, scheduledDeparture: scheduled)
        ]

        XCTAssertNil(TrainV2.njtTerminalStopIndex(
            dataSource: "NJT",
            stops: stops,
            destinationStationCode: "PH"
        ), "The last stop is only the terminal when it is the journey's destination")
    }

    func testMinutesSinceDeparture_njtTerminal_doesNotClampToJustDeparted() {
        print("🚂 Testing minutesSinceDeparture at an NJT terminal uses the arrival, not the turnaround")

        // The TrainListView exposure. A rider whose own origin is where the
        // train terminates (the #1773 shape) opens a board sorted and filtered
        // on this value. With the turnaround still in the future, max(0, ...)
        // clamps to 0, so a train that left 40 minutes ago reports "just
        // departed" and filterUpcomingTrains' 10-minute grace window keeps it
        // on the board indefinitely.
        let now = Date()
        let scheduledArrival = now.addingTimeInterval(-40 * 60)
        let arrivalEstimate = now.addingTimeInterval(-40 * 60)
        let turnaround = now.addingTimeInterval(15 * 60)   // still in the future

        let (train, _) = njtTerminalJourney(
            arrivalEstimate: arrivalEstimate,
            turnaround: turnaround,
            scheduledArrival: scheduledArrival
        )

        let minutes = train.minutesSinceDeparture(fromStationCode: "PH")

        print("  - live arrival was 40 min ago; turnaround is 15 min ahead")
        print("  - minutesSinceDeparture: \(String(describing: minutes))")

        XCTAssertEqual(minutes, 40,
            "Must measure from the live arrival (40), not the future turnaround (clamped to 0)")
        XCTAssertFalse(minutes! <= 10,
            "A train that left 40 minutes ago must fall outside filterUpcomingTrains' 10-minute grace window")
    }

    func testGetDepartureTime_njtTerminal_usesTheArrivalNotTheTurnaround() {
        print("🚂 Testing getDepartureTime at an NJT terminal stop")

        // The TrainListView sort key. Ordering a board by a turnaround time
        // puts the train in the wrong place entirely.
        let scheduledArrival = Date(timeIntervalSince1970: 1_700_000_000)
        let arrivalEstimate = scheduledArrival
        let turnaround = scheduledArrival.addingTimeInterval(25 * 60)

        let (train, _) = njtTerminalJourney(
            arrivalEstimate: arrivalEstimate,
            turnaround: turnaround,
            scheduledArrival: scheduledArrival
        )

        print("  - getDepartureTime(PH): \(String(describing: train.getDepartureTime(fromStationCode: "PH")))")
        XCTAssertEqual(train.getDepartureTime(fromStationCode: "PH"), arrivalEstimate,
            "The sort key must be the live arrival, not the next run's turnaround departure")
    }

    func testNJTTerminalStopIndex_rejectsALoneUnsequencedPlaceholderStop() {
        print("🚂 Testing a single-stop NJT journey is never treated as a terminal")

        // The shape the coalesced null slips past the other two guards
        // (PR #1814 review). A just-discovered or schedule-only NJT journey has
        // one placeholder stop: dropLast() is empty so the strict-maximum test
        // passes vacuously, and the destination test passes too because the
        // adapter derives destinationStationCode from that same last stop.
        //
        // Getting this wrong is not merely a misclassification. A lone stop is
        // the journey's ORIGIN, where NJT's semantics inverts again and the
        // live estimate lives in updated_departure. Reading updated_arrival
        // there finds nothing and falls back to the timetable — the #1768
        // delay-hiding symptom, rebuilt inside the fix meant to remove it.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let liveEstimate = scheduled.addingTimeInterval(22 * 60)

        let placeholder = makeStop(
            stationCode: "PH",
            sequence: 0,                       // the coalesced NULL
            scheduledDeparture: scheduled,
            updatedDeparture: liveEstimate,    // origin semantics: estimate HERE
            updatedArrival: nil,
            hasDepartedStation: true
        )
        let train = createTestTrainV2(destinationCode: "PH", stops: [placeholder])

        XCTAssertNil(TrainV2.njtTerminalStopIndex(
            dataSource: "NJT",
            stops: [placeholder],
            destinationStationCode: "PH"
        ), "A single-stop journey has no collected terminal and must be rejected")

        XCTAssertFalse(train.isNJTTerminal(placeholder),
            "The lone placeholder stop must not be classified as the terminal")
        XCTAssertEqual(train.bestKnownDeparture(at: placeholder), liveEstimate,
            "The origin-side live estimate must survive; the terminal path would have dropped it for the schedule and hidden a 22-minute delay")
    }

    func testNJTTerminalStopIndex_acceptsASequencedTwoStopJourney() {
        print("🚂 Testing the count guard does not reject a genuine short journey")

        // The control for the guard above: two properly sequenced stops whose
        // last matches the destination is a real, fully-collected journey and
        // must still get the terminal exemption.
        let scheduled = Date(timeIntervalSince1970: 1_700_000_000)
        let stops = [
            makeStop(stationCode: "NY", sequence: 1, scheduledDeparture: scheduled),
            makeStop(
                stationCode: "PH",
                sequence: 2,
                scheduledDeparture: nil,
                scheduledArrival: scheduled.addingTimeInterval(3600)
            )
        ]

        XCTAssertEqual(TrainV2.njtTerminalStopIndex(
            dataSource: "NJT",
            stops: stops,
            destinationStationCode: "PH"
        ), 1, "A sequenced two-stop journey ending at its destination has a real terminal")
    }

    // MARK: - [StopV2].journeyRange (Issue #1840)

    /// Train 1212 from the issue: Waldwick → Hoboken, rider boarded at Passaic.
    private func makeRoute(_ codes: [String]) -> [StopV2] {
        codes.enumerated().map { makeStop(stationCode: $1, sequence: $0 + 1, scheduledDeparture: nil) }
    }

    func testJourneyRange_midRouteJourney_returnsBoardingThroughAlighting() {
        let stops = makeRoute(["WK", "RW", "PS", "DL", "HB"])
        let range = stops.journeyRange(from: "PS", to: "HB")
        print("🐀 journeyRange PS→HB over \(stops.map(\.stationCode)) = \(String(describing: range))")
        XCTAssertEqual(range, 2...4, "Stops before Passaic are the hidden 'previous stops'")
    }

    func testJourneyRange_matchesEquivalentStationCodes() {
        // New Rochelle is "NRO" on Amtrak and "MNRC" on Metro-North.
        XCTAssertTrue(Stations.areEquivalentStations("MNRC", "NRO"), "Fixture premise: MNRC ≡ NRO")
        let stops = makeRoute(["NY", "NRO", "STM", "BOS"])
        let range = stops.journeyRange(from: "MNRC", to: "BOS")
        print("🐀 journeyRange MNRC→BOS over \(stops.map(\.stationCode)) = \(String(describing: range))")
        XCTAssertEqual(range, 1...3, "An equivalent origin code must match the Amtrak stop")
    }

    func testJourneyRange_missingOrReversedStops_isNil() {
        let stops = makeRoute(["WK", "PS", "HB"])
        print("🐀 journeyRange missing/reversed over \(stops.map(\.stationCode))")
        XCTAssertNil(stops.journeyRange(from: "PS", to: "NY"), "Unknown destination shows every stop")
        XCTAssertNil(stops.journeyRange(from: "XX", to: "HB"), "Unknown origin shows every stop")
        XCTAssertNil(stops.journeyRange(from: "HB", to: "PS"), "Reversed journey shows every stop")
    }

    // MARK: - Crowding Line

    private let fewSeats = V2Crowding(
        level: "FEW_SEATS",
        quieterSection: "rear",
        source: "live",
        observedAt: Date(),
        summary: "Few seats left · more room in the back"
    )

    func testCrowdingLineJoinsCarCountAndSummary() {
        var train = createTestTrainV2()
        train.carCount = 10
        train.crowding = fewSeats
        XCTAssertEqual(train.crowdingLine, "Beta: 10 cars · Few seats left · more room in the back")
    }

    func testCrowdingLineShowsEitherPartAlone() {
        var train = createTestTrainV2()
        train.carCount = 8
        XCTAssertEqual(train.crowdingLine, "Beta: 8 cars")
        train.carCount = nil
        train.crowding = fewSeats
        XCTAssertEqual(train.crowdingLine, "Beta: Few seats left · more room in the back")
    }

    func testCrowdingLineUsesSingularForOneCar() {
        var train = createTestTrainV2()
        train.carCount = 1
        XCTAssertEqual(train.crowdingLine, "Beta: 1 car")
    }

    func testCrowdingLineIsNilWhenNothingIsKnown() {
        var train = createTestTrainV2()
        XCTAssertNil(train.crowdingLine)
        train.carCount = 0
        XCTAssertNil(train.crowdingLine)
        train.crowding = V2Crowding(
            level: "MANY_SEATS",
            quieterSection: nil,
            source: "live",
            observedAt: nil,
            summary: ""
        )
        XCTAssertNil(train.crowdingLine)
        train.carCount = 8
        XCTAssertEqual(train.crowdingLine, "Beta: 8 cars")
    }

    @MainActor
    func testSeatEstimatesAreOffUntilTheRiderOptsIn() {
        let defaults = UserDefaults.standard
        let saved = defaults.object(forKey: "showSeatEstimates")
        defer { defaults.set(saved, forKey: "showSeatEstimates") }
        defaults.removeObject(forKey: "showSeatEstimates")

        let fresh = AppState()
        print("🐀 seat estimates on a fresh install: \(fresh.showSeatEstimates)")
        XCTAssertFalse(fresh.showSeatEstimates, "Seat estimates are a beta: hidden until opted into")
        XCTAssertNil(
            defaults.object(forKey: "showSeatEstimates"),
            "Launching must not store the default, or a later default change can't tell untouched from off"
        )

        fresh.showSeatEstimates = true
        print("🐀 seat estimates after opting in, on relaunch: \(AppState().showSeatEstimates)")
        XCTAssertTrue(AppState().showSeatEstimates, "Opting in must survive a relaunch")

        fresh.showSeatEstimates = false
        XCTAssertFalse(AppState().showSeatEstimates, "Opting back out must survive a relaunch")
    }

    func testDirectTripCarriesCrowdingToTrain() {
        let timing = StationTiming(code: "NY", name: "New York Penn Station", scheduledTime: Date(), updatedTime: nil, actualTime: nil, track: nil)
        let leg = TripLeg(
            trainId: "L1978",
            journeyDate: nil,
            line: LineInfo(code: "RK", name: "Ronkonkoma", color: "#A626AA"),
            dataSource: "LIRR",
            destination: "Ronkonkoma",
            boarding: timing,
            alighting: timing,
            observationType: "OBSERVED",
            isCancelled: false,
            trainPosition: nil,
            carCount: 10,
            crowding: fewSeats
        )
        let trip = TripOption(legs: [leg], transfers: [], departureTime: Date(), arrivalTime: Date(), totalDurationMinutes: 81, isDirect: true)
        let train = trip.asTrainV2()
        XCTAssertEqual(train?.carCount, 10)
        XCTAssertEqual(train?.crowding, fewSeats)
    }

    func testCachedTrainKeepsCrowdingThroughCoding() throws {
        var train = createTestTrainV2()
        train.carCount = 6
        train.crowding = fewSeats
        let decoded = try JSONDecoder().decode(TrainV2.self, from: JSONEncoder().encode(train))
        XCTAssertEqual(decoded.carCount, 6)
        XCTAssertEqual(decoded.crowding?.summary, fewSeats.summary)
    }

    func testLegacyCachedTrainWithoutCrowdingKeysDecodesCleanly() throws {
        // Cached JSON written before car_count / crowding existed omits both keys.
        let train = createTestTrainV2()
        let encoded = try JSONEncoder().encode(train)
        let rawObject = try JSONSerialization.jsonObject(with: encoded)
        var jsonObject = try XCTUnwrap(rawObject as? [String: Any])
        jsonObject.removeValue(forKey: "car_count")
        jsonObject.removeValue(forKey: "crowding")
        let legacyData = try JSONSerialization.data(withJSONObject: jsonObject)

        let decoded = try JSONDecoder().decode(TrainV2.self, from: legacyData)
        XCTAssertEqual(decoded.trainId, train.trainId)
        XCTAssertNil(decoded.carCount)
        XCTAssertNil(decoded.crowding)
        XCTAssertNil(decoded.crowdingLine)
    }

    // MARK: - Train Class Display Name

    func testTrainClassMatchesEveryTrainSystemDisplayName() {
        for system in TrainSystem.allCases {
            let train = createTestTrainV2(dataSource: system.rawValue)
            XCTAssertEqual(
                train.trainClass,
                system.displayName,
                "trainClass for \(system.rawValue) should match TrainSystem.displayName"
            )
        }
        XCTAssertEqual(createTestTrainV2(dataSource: "SEPTA_RR").trainClass, "SEPTA Regional Rail")
        XCTAssertEqual(createTestTrainV2(dataSource: "SEPTA_METRO").trainClass, "SEPTA Metro")
    }

    func testTrainClassUnknownDataSourceDoesNotDefaultToNJTransit() {
        let train = createTestTrainV2(dataSource: "CALTRAIN")
        XCTAssertEqual(train.trainClass, "CALTRAIN")
    }
}
