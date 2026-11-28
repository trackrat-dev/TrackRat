import XCTest
@testable import TrackRat

@available(iOS 16.1, *)
@MainActor
class LiveActivityServiceTests: XCTestCase {

    var liveActivityService: LiveActivityService!

    override func setUp() {
        super.setUp()
        liveActivityService = LiveActivityService.shared
    }

    override func tearDown() {
        liveActivityService = nil
        super.tearDown()
    }

    // MARK: - Basic Tests

    func testServiceInitialization() {
        XCTAssertNotNil(liveActivityService)
        XCTAssertFalse(liveActivityService.isActivityActive)
    }

    // MARK: - Journey Progress Tests

    func testJourneyProgressCalculation() {
        let train = MockDataFactory.createMockTrainV2(
            trainId: "PROGRESS123",
            fromStationCode: "NY",
            destination: "Philadelphia",
            departureTime: Date().addingTimeInterval(-1800) // 30 min ago
        )

        // Test progress calculation
        let progress = train.calculateJourneyProgress(from: "NY", toCode: "PH")

        // Since we have 2 stops and haven't marked any as departed,
        // progress should be 0
        XCTAssertEqual(progress, 0.0, accuracy: 0.01)
    }

    func testTrainDepartureDetection() {
        let train = MockDataFactory.createMockTrainV2(
            trainId: "DEPT123",
            fromStationCode: "NY"
        )

        // By default, train hasn't departed
        let hasDeparted = train.hasTrainDepartedFromStation("NY")
        XCTAssertFalse(hasDeparted)
    }

    // MARK: - Content State Tests

    func testLiveActivityContentState() {
        let train = MockDataFactory.createMockTrainV2(
            trainId: "CONTENT123",
            fromStationCode: "NY",
            destination: "Philadelphia"
        )

        let contentState = train.toLiveActivityContentState(from: "NY", toCode: "PH", toName: "Philadelphia")

        XCTAssertNotNil(contentState.status)
        XCTAssertNotNil(contentState.journeyProgress)
        XCTAssertNotNil(contentState.status)
        XCTAssertEqual(contentState.journeyProgress, 0.0, accuracy: 0.01)
    }

    func testActivityAttributesMatchTrainRequiresDataSourceWhenPresent() {
        let attributes = makeActivityAttributes(trainId: "3254", dataSource: "NJT")

        XCTAssertTrue(attributes.matchesTrain(trainId: "3254", dataSource: "NJT"))
        XCTAssertFalse(attributes.matchesTrain(trainId: "3254", dataSource: "AMTRAK"))
    }

    func testActivityAttributesMatchTrainFallsBackForLegacyActivities() {
        let attributes = makeActivityAttributes(trainId: "3254", dataSource: nil)

        XCTAssertTrue(attributes.matchesTrain(trainId: "3254", dataSource: "AMTRAK"))
    }

    private func makeActivityAttributes(trainId: String, dataSource: String?) -> TrainActivityAttributes {
        TrainActivityAttributes(
            trainNumber: trainId,
            trainId: trainId,
            routeDescription: "New York -> Philadelphia",
            origin: "New York",
            destination: "Philadelphia",
            originStationCode: "NY",
            destinationStationCode: "PH",
            departureTime: Date(),
            scheduledArrivalTime: Date().addingTimeInterval(3600),
            theme: "black",
            dataSource: dataSource
        )
    }

    // MARK: - Predicted Track Tests

    /// Build a content state with the new prediction fields populated.
    /// Keeps the unrelated fields neutral so tests focus on prediction behavior.
    private func makeContentState(
        track: String?,
        predictedTrack: String?,
        predictedTrackConfidence: Double?
    ) -> TrainActivityAttributes.ContentState {
        TrainActivityAttributes.ContentState(
            status: "BOARDING",
            track: track,
            currentStopName: "New York Penn Station",
            nextStopName: "Newark Penn Station",
            delayMinutes: 0,
            journeyProgress: 0.0,
            dataTimestamp: Date().timeIntervalSince1970,
            scheduledDepartureTime: nil,
            scheduledArrivalTime: nil,
            nextStopArrivalTime: nil,
            nextStopCode: "NP",
            hasTrainDeparted: false,
            predictedTrack: predictedTrack,
            predictedTrackConfidence: predictedTrackConfidence,
            originStationCode: "NY",
            destinationStationCode: "PH"
        )
    }

    func testPredictedTrackDisplay_returnsNilWhenActualTrackAssigned() {
        let state = makeContentState(track: "4", predictedTrack: "7", predictedTrackConfidence: 0.95)
        XCTAssertNil(state.predictedTrackDisplay,
                     "Actual track must always win over prediction so we never show a wrong-track guess")
        XCTAssertFalse(state.hasPredictedTrack)
    }

    func testPredictedTrackDisplay_returnsNilWhenNoPrediction() {
        let state = makeContentState(track: nil, predictedTrack: nil, predictedTrackConfidence: nil)
        XCTAssertNil(state.predictedTrackDisplay)
        XCTAssertFalse(state.hasPredictedTrack)
    }

    func testPredictedTrackDisplay_returnsNilWhenPredictionEmpty() {
        let state = makeContentState(track: nil, predictedTrack: "", predictedTrackConfidence: 0.9)
        XCTAssertNil(state.predictedTrackDisplay,
                     "Empty prediction string must be treated as no prediction")
        XCTAssertFalse(state.hasPredictedTrack)
    }

    func testPredictedTrackDisplay_returnsNilWhenConfidenceBelowFloor() {
        let floor = TrainActivityAttributes.ContentState.predictedTrackConfidenceFloor
        let state = makeContentState(track: nil, predictedTrack: "7", predictedTrackConfidence: floor - 0.01)
        XCTAssertNil(state.predictedTrackDisplay,
                     "Confidence below the floor must suppress the prediction to avoid noisy guesses")
        XCTAssertFalse(state.hasPredictedTrack)
    }

    func testPredictedTrackDisplay_returnsTildePrefixedTrackAtFloor() {
        let floor = TrainActivityAttributes.ContentState.predictedTrackConfidenceFloor
        let state = makeContentState(track: nil, predictedTrack: "7", predictedTrackConfidence: floor)
        XCTAssertEqual(state.predictedTrackDisplay, "~T7",
                       "Exactly at the floor confidence the predicted track must be shown")
        XCTAssertTrue(state.hasPredictedTrack)
    }

    func testPredictedTrackDisplay_returnsTildePrefixedTrackWhenHighConfidence() {
        let state = makeContentState(track: nil, predictedTrack: "4", predictedTrackConfidence: 0.92)
        XCTAssertEqual(state.predictedTrackDisplay, "~T4")
        XCTAssertTrue(state.hasPredictedTrack)
    }

    func testPredictedTrackDisplay_returnsNilWhenEmptyTrackAssigned() {
        // Some backends report an empty-string track instead of nil while a real assignment is pending;
        // we treat that as "no actual track" and still surface the prediction.
        let state = makeContentState(track: "", predictedTrack: "9", predictedTrackConfidence: 0.8)
        XCTAssertEqual(state.predictedTrackDisplay, "~T9",
                       "Empty actual track must not block the prediction")
    }

    func testDisplayablePredictedTrack_returnsRawValueWhenPredictionShown() {
        let state = makeContentState(track: nil, predictedTrack: "12", predictedTrackConfidence: 0.7)
        XCTAssertEqual(state.displayablePredictedTrack, "12",
                       "Lock screen uses the raw track value because it adds its own 'Track' prefix")
        XCTAssertEqual(state.predictedTrackDisplay, "~T12",
                       "Compact surfaces use the tilde-prefixed display value")
    }

    func testDisplayablePredictedTrack_returnsNilWhenSuppressed() {
        let state = makeContentState(track: nil, predictedTrack: "12", predictedTrackConfidence: 0.1)
        XCTAssertNil(state.displayablePredictedTrack,
                     "Low-confidence predictions must be suppressed from the lock-screen text")
    }

    func testExtractPredictedTrack_returnsNothingWhenTrainHasActualTrack() {
        // MockDataFactory sets track: "11" on the departure stop and the train track field
        let train = MockDataFactory.createMockTrainV2(trainId: "T1", fromStationCode: "NY")
        // Sanity check: the mock factory's track is non-nil
        XCTAssertNotNil(train.track, "Test relies on the mock having an assigned track")

        let (predicted, confidence) = LiveActivityService.extractPredictedTrack(from: train)
        XCTAssertNil(predicted)
        XCTAssertNil(confidence)
    }

    // MARK: - Tracking Window Tests (issue #1979)

    func testTrackingWindowIsSixHoursInsideApplesEightHourLimit() {
        print("maxTrackingWindow = \(LiveActivityService.maxTrackingWindow)s")
        XCTAssertEqual(LiveActivityService.maxTrackingWindow, 6 * 60 * 60)
        XCTAssertLessThan(LiveActivityService.maxTrackingWindow, 8 * 60 * 60,
                          "Must fit inside Apple's 8h Live Activity lifetime")
    }

    func testTrackingUnavailableReason_nilWhenArrivalInsideWindow() {
        let now = Date()
        // Mock arrives at PH one hour after departure: departs 4h out, arrives 5h out.
        let train = MockDataFactory.createMockTrainV2(departureTime: now.addingTimeInterval(4 * 3600))
        let reason = LiveActivityService.trackingUnavailableReason(for: train, to: "PH", now: now)
        print("arrival +5h reason: \(reason ?? "nil")")
        XCTAssertNil(reason)
    }

    func testTrackingUnavailableReason_countsTripDurationNotJustDeparture() {
        let now = Date()
        // Departs 5.5h out (inside 6h) but arrives 6.5h out, after pushes would stop.
        let train = MockDataFactory.createMockTrainV2(departureTime: now.addingTimeInterval(5.5 * 3600))
        let reason = LiveActivityService.trackingUnavailableReason(for: train, to: "PH", now: now)
        let expectedFrom = now.addingTimeInterval(0.5 * 3600)
        print("arrival +6.5h reason: \(reason ?? "nil")")
        XCTAssertEqual(reason, "Updates from \(DateFormatter.easternTimeShort.string(from: expectedFrom))")
    }

    func testTrackingUnavailableReason_usesDelayAdjustedArrival() {
        let now = Date()
        // Scheduled arrival 5.5h out, but a 45 min delay on the destination stop pushes it past 6h.
        var train = MockDataFactory.createMockTrainV2(departureTime: now.addingTimeInterval(4.5 * 3600))
        let scheduledArrival = now.addingTimeInterval(5.5 * 3600)
        train.stops?[1] = StopV2(
            stationCode: "PH", stationName: "Philadelphia", sequence: 2,
            scheduledArrival: scheduledArrival, scheduledDeparture: nil,
            updatedArrival: scheduledArrival.addingTimeInterval(45 * 60), updatedDeparture: nil,
            actualArrival: nil, actualDeparture: nil, track: nil, rawStatus: nil,
            hasDepartedStation: false, predictedArrival: nil, predictedArrivalSamples: nil
        )
        let reason = LiveActivityService.trackingUnavailableReason(for: train, to: "PH", now: now)
        print("delayed arrival +6.25h reason: \(reason ?? "nil")")
        XCTAssertNotNil(reason, "A delay that pushes arrival past the window must block the start")
    }

    func testTrackingUnavailableReason_cancelledAndCompleted() {
        let soon = Date().addingTimeInterval(600)
        let cancelled = MockDataFactory.createMockTrainV2(departureTime: soon, isCancelled: true)
        let completed = MockDataFactory.createMockTrainV2(departureTime: soon, isCompleted: true)
        XCTAssertEqual(LiveActivityService.trackingUnavailableReason(for: cancelled, to: "PH"), "Cancelled")
        XCTAssertEqual(LiveActivityService.trackingUnavailableReason(for: completed, to: "PH"), "Trip completed")
    }

    func testStartTrackingTrainRefusesFarFutureTrainWithoutStarting() async {
        let train = MockDataFactory.createMockTrainV2(departureTime: Date().addingTimeInterval(12 * 3600))
        do {
            try await liveActivityService.startTrackingTrain(
                train, from: "NY", to: "PH", origin: "New York Penn Station", destination: "Philadelphia"
            )
            XCTFail("Start must be refused for a train arriving 13h out")
        } catch LiveActivityError.trainNotTrackable(let reason) {
            print("refused with: \(reason)")
            XCTAssertTrue(reason.hasPrefix("Updates from "))
        } catch {
            XCTFail("Expected trainNotTrackable, got \(error)")
        }
        XCTAssertNil(liveActivityService.currentActivity)
    }
}
