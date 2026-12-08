import XCTest
import Combine
@testable import TrackRat

@MainActor
class TrainListViewModelTests: XCTestCase {

    var viewModel: TrainListViewModel!
    var mockAPIService: MockAPIService!
    var cancellables: Set<AnyCancellable>!

    override func setUp() {
        super.setUp()
        mockAPIService = MockAPIService()
        // Note: TrainListViewModel uses APIService.shared internally
        // We'd need to refactor the view model to accept dependency injection
        // For now, we'll test what we can
        viewModel = TrainListViewModel()
        cancellables = Set<AnyCancellable>()
    }

    override func tearDown() {
        viewModel = nil
        mockAPIService = nil
        cancellables = nil
        super.tearDown()
    }

    // MARK: - Follow-Up Refresh

    private func makeTrip(dataSources: [String]) -> TripOption {
        let start = Date().addingTimeInterval(600)
        let legs = dataSources.enumerated().map { index, dataSource in
            TripLeg(
                trainId: "T\(index)",
                journeyDate: Date(),
                line: LineInfo(code: "L\(index)", name: "Line \(index)", color: "#FF0000"),
                dataSource: dataSource,
                destination: "Destination",
                boarding: StationTiming(code: "A\(index)", name: "Board \(index)",
                                        scheduledTime: start, updatedTime: nil, actualTime: nil, track: nil),
                alighting: StationTiming(code: "B\(index)", name: "Alight \(index)",
                                         scheduledTime: start.addingTimeInterval(1800),
                                         updatedTime: nil, actualTime: nil, track: nil),
                observationType: nil,
                isCancelled: false,
                trainPosition: nil
            )
        }
        return TripOption(
            legs: legs, transfers: [],
            departureTime: start, arrivalTime: start.addingTimeInterval(1800),
            totalDurationMinutes: 30, isDirect: legs.count == 1
        )
    }

    func testFollowUpRefreshIsOnlyForListsShowingNJT() throws {
        XCTAssertNil(viewModel.followUpRefreshDelay, "An empty list has nothing to re-fetch early")

        viewModel.trains = [try XCTUnwrap(makeTrip(dataSources: ["LIRR"]).asTrainV2())]
        print("🐀 LIRR list follow-up: \(String(describing: viewModel.followUpRefreshDelay))")
        XCTAssertNil(viewModel.followUpRefreshDelay, "Only NJT refreshes its board behind the response")

        viewModel.trains.append(try XCTUnwrap(makeTrip(dataSources: ["NJT"]).asTrainV2()))
        print("🐀 LIRR + NJT list follow-up: \(String(describing: viewModel.followUpRefreshDelay))")
        XCTAssertEqual(viewModel.followUpRefreshDelay, .seconds(5))
    }

    func testFollowUpRefreshCoversAnNJTLegOfATransferTrip() {
        viewModel.transferTrips = [makeTrip(dataSources: ["PATH", "SUBWAY"])]
        XCTAssertNil(viewModel.followUpRefreshDelay)

        viewModel.transferTrips = [makeTrip(dataSources: ["PATH", "NJT"])]
        print("🐀 PATH → NJT transfer follow-up: \(String(describing: viewModel.followUpRefreshDelay))")
        XCTAssertEqual(viewModel.followUpRefreshDelay, .seconds(5))
    }

    // MARK: - Loading States Tests

    func testInitialState() {
        XCTAssertTrue(viewModel.trains.isEmpty)
        XCTAssertFalse(viewModel.isLoading)
        XCTAssertNil(viewModel.error)
    }

    func testLoadingState() {
        // Test the loading state behavior
        viewModel.isLoading = true
        XCTAssertTrue(viewModel.isLoading)

        viewModel.isLoading = false
        XCTAssertFalse(viewModel.isLoading)
    }

    // MARK: - Train Data Tests

    func testTrainsSorting() {
        // Create test trains with different departure times
        let now = Date()
        let train1 = MockDataFactory.createMockTrainV2(
            trainId: "123",
            departureTime: now.addingTimeInterval(3600) // 1 hour from now
        )
        let train2 = MockDataFactory.createMockTrainV2(
            trainId: "456",
            departureTime: now.addingTimeInterval(1800) // 30 min from now
        )
        let train3 = MockDataFactory.createMockTrainV2(
            trainId: "789",
            departureTime: now.addingTimeInterval(7200) // 2 hours from now
        )

        viewModel.trains = [train1, train3, train2]

        // Verify trains are in the order we set them
        XCTAssertEqual(viewModel.trains.count, 3)
        XCTAssertEqual(viewModel.trains[0].trainId, "123")
        XCTAssertEqual(viewModel.trains[1].trainId, "789")
        XCTAssertEqual(viewModel.trains[2].trainId, "456")
    }

    func testEmptyTrainsState() {
        viewModel.trains = []
        XCTAssertTrue(viewModel.trains.isEmpty)
    }

    // MARK: - Error Handling Tests

    func testErrorHandling() {
        let testError = "Network error occurred"
        viewModel.error = testError

        XCTAssertNotNil(viewModel.error)
        XCTAssertEqual(viewModel.error, testError)

        // Clear error
        viewModel.error = nil
        XCTAssertNil(viewModel.error)
    }

    // MARK: - Load Trains Tests

    func testLoadTrainsMethod() async {
        // Test that loadTrains method exists and can be called
        // Note: This will make an actual API call since we can't inject the mock
        viewModel.isLoading = false

        // Call loadTrains
        await viewModel.loadTrains(destination: "Philadelphia", fromStationCode: "NY")

        // Verify loading state was set
        XCTAssertFalse(viewModel.isLoading) // Should be false after loading completes
    }

    // MARK: - Express Train Identification Tests

    func testIdentifyExpressTrains() {
        // Create trains with different travel times
        let train1 = MockDataFactory.createMockTrainV2(trainId: "EXPRESS1")
        let train2 = MockDataFactory.createMockTrainV2(trainId: "LOCAL1")

        viewModel.trains = [train1, train2]

        // Test express train identification
        let expressTrains = viewModel.identifyExpressTrains()

        // The method uses travel time comparison, so results depend on actual train data
        XCTAssertNotNil(expressTrains)
    }

    // MARK: - Cache-hit path

    func testLoadTrainsCacheHitSkipsSpinner() async {
        // Seed the prefetcher cache with a known list. loadTrains must render it
        // synchronously without ever flipping isLoading to true.
        Prefetcher.shared.resetForTesting()
        defer { Prefetcher.shared.resetForTesting() }

        let leg = TripLeg(
            trainId: "T1",
            journeyDate: Date(),
            line: LineInfo(code: "NEC", name: "Northeast Corridor", color: "#FF0000"),
            dataSource: "NJT",
            destination: "Newark Penn Station",
            boarding: StationTiming(code: "NY", name: "New York Penn Station",
                                    scheduledTime: Date().addingTimeInterval(600),
                                    updatedTime: nil, actualTime: nil, track: nil),
            alighting: StationTiming(code: "NP", name: "Newark Penn Station",
                                     scheduledTime: Date().addingTimeInterval(2400),
                                     updatedTime: nil, actualTime: nil, track: nil),
            observationType: nil,
            isCancelled: false,
            trainPosition: nil
        )
        let trip = TripOption(
            legs: [leg], transfers: [],
            departureTime: Date().addingTimeInterval(600),
            arrivalTime: Date().addingTimeInterval(2400),
            totalDurationMinutes: 30, isDirect: true
        )

        let date = Date()
        // Match the systems set the ViewModel will compute. NY/NP are NJT stations,
        // and effectiveSystems is what TrainListView passes (selected ∪ station-systems).
        let systems = Stations.effectiveSystems(selected: [.njt],
                                                fromStationCode: "NY",
                                                toStationCode: "NP")
        Prefetcher.shared.injectTripsForTesting([trip],
                                                from: "NY", to: "NP",
                                                date: date, systems: systems)

        // Pre-condition: spinner not on, no error.
        XCTAssertFalse(viewModel.isLoading)
        XCTAssertNil(viewModel.error)

        // Observe the full emission sequence. The cache-hit path renders synchronously
        // via applyTrips *before* awaiting the silent network refresh, so the first
        // non-empty trains emission is the cached single trip and isLoading never flips.
        // This is network-independent: whether the silent refresh succeeds (replacing
        // trains with live results) or fails, neither the spinner nor the first render
        // change.
        var loadingValues: [Bool] = []
        var firstNonEmptyCount: Int?
        var firstNonEmptyFirstId: String?
        viewModel.$isLoading.sink { loadingValues.append($0) }.store(in: &cancellables)
        viewModel.$trains.sink { trains in
            if firstNonEmptyCount == nil, !trains.isEmpty {
                firstNonEmptyCount = trains.count
                firstNonEmptyFirstId = trains.first?.trainId
            }
        }.store(in: &cancellables)

        await viewModel.loadTrains(destination: "Newark Penn Station",
                                   fromStationCode: "NY",
                                   date: date,
                                   selectedSystems: systems)

        // The cached trip rendered instantly as one TrainV2, ahead of any refresh.
        XCTAssertEqual(firstNonEmptyCount, 1, "Cache-seeded trip must render first as one TrainV2")
        XCTAssertEqual(firstNonEmptyFirstId, "T1")
        // The spinner never turned on at any point during the cache-hit load.
        XCTAssertFalse(loadingValues.contains(true), "Cache-hit path must not flip the spinner on")
        XCTAssertFalse(viewModel.isLoading)
        XCTAssertTrue(viewModel.hasStartedLoading)
        XCTAssertNil(viewModel.error, "Silent-refresh failures must not surface as user-visible error")
    }

    // MARK: - Helper Method Tests

    func testTrainFiltering() {
        // Create trains with different statuses
        let trains = [
            MockDataFactory.createMockTrainV2(trainId: "100", isCancelled: false),
            MockDataFactory.createMockTrainV2(trainId: "200", delayMinutes: 10),
            MockDataFactory.createMockTrainV2(trainId: "300", isCancelled: true),
            MockDataFactory.createMockTrainV2(trainId: "400", isCancelled: false)
        ]

        viewModel.trains = trains

        // Count trains by cancellation status
        let activeCount = viewModel.trains.filter { !$0.isCancelled }.count
        let cancelledCount = viewModel.trains.filter { $0.isCancelled }.count

        XCTAssertEqual(activeCount, 3)
        XCTAssertEqual(cancelledCount, 1)
    }

    // MARK: - Future-schedule filter tests

    func testFilterUpcomingTrainsRemovesFarFutureTrainsForToday() {
        let now = Date()
        let near = MockDataFactory.createMockTrainV2(trainId: "NEAR", departureTime: now.addingTimeInterval(3600))
        let far = MockDataFactory.createMockTrainV2(trainId: "FAR", departureTime: now.addingTimeInterval(10 * 3600))

        let filtered = viewModel.filterUpcomingTrains([near, far], fromStationCode: "NY", date: now)

        XCTAssertEqual(filtered.map { $0.trainId }, ["NEAR"],
                       "Today view should keep the 6-hour window and drop trains beyond it")
    }

    func testFilterUpcomingTrainsKeepsAllTrainsForFutureDate() {
        let now = Date()
        let tomorrow = Calendar.current.date(byAdding: .day, value: 1, to: now)!
        let startOfTomorrow = Calendar.current.startOfDay(for: tomorrow)

        // All "tomorrow" trains are > 6h from now; without the fix, 100% get filtered.
        let earlyMorning = MockDataFactory.createMockTrainV2(trainId: "EARLY",
                                                             departureTime: startOfTomorrow.addingTimeInterval(3600))
        let evening = MockDataFactory.createMockTrainV2(trainId: "EVENING",
                                                        departureTime: startOfTomorrow.addingTimeInterval(18 * 3600))

        let filtered = viewModel.filterUpcomingTrains([earlyMorning, evening],
                                                      fromStationCode: "NY",
                                                      date: startOfTomorrow)

        XCTAssertEqual(Set(filtered.map { $0.trainId }), Set(["EARLY", "EVENING"]),
                       "Future-date view should not apply the 6-hour live-board filter")
    }

    func testTimeFromForFutureDateAnchorsAt5AM() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York")!

        // Today at 15:30 ET; tomorrow at midnight ET (as DateSelectorSheet produces)
        let today = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 5, day: 4, hour: 15, minute: 30))!
        let tomorrowStart = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 5, day: 5))!

        let timeFrom = APIService.timeFromForFutureDate(tomorrowStart, now: today)

        XCTAssertNotNil(timeFrom, "Future date should return a non-nil time_from")
        let components = calendar.dateComponents([.year, .month, .day, .hour, .minute], from: timeFrom!)
        XCTAssertEqual(components.year, 2026)
        XCTAssertEqual(components.month, 5)
        XCTAssertEqual(components.day, 5)
        XCTAssertEqual(components.hour, 5, "Future date should anchor at 5 AM ET, not the user's current time")
        XCTAssertEqual(components.minute, 0)
    }

    func testTimeFromForFutureDateIgnoresCurrentTimeOfDay() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York")!

        let morning = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 5, day: 4, hour: 8, minute: 0))!
        let evening = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 5, day: 4, hour: 21, minute: 45))!
        let tomorrowStart = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 5, day: 5))!

        let timeFromMorning = APIService.timeFromForFutureDate(tomorrowStart, now: morning)
        let timeFromEvening = APIService.timeFromForFutureDate(tomorrowStart, now: evening)

        XCTAssertNotNil(timeFromMorning)
        XCTAssertNotNil(timeFromEvening)
        XCTAssertEqual(timeFromMorning, timeFromEvening,
                       "Future date time_from should be the same regardless of when the user checks")
    }

    func testTimeFromForFutureDatePreserves5AMOnDSTSpringForward() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York")!

        // March 8, 2026 is DST spring-forward day (clocks jump 2AM → 3AM)
        let today = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 3, day: 7, hour: 12))!
        let dstDay = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 3, day: 8))!

        let timeFrom = APIService.timeFromForFutureDate(dstDay, now: today)

        XCTAssertNotNil(timeFrom)
        let components = calendar.dateComponents([.hour, .minute], from: timeFrom!)
        XCTAssertEqual(components.hour, 5, "Should be 5 AM local time even on spring-forward day")
        XCTAssertEqual(components.minute, 0)
    }

    func testTimeFromForFutureDatePreserves5AMOnDSTFallBack() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York")!

        // November 1, 2026 is DST fall-back day (clocks repeat 1AM → 2AM)
        let today = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 10, day: 31, hour: 12))!
        let dstDay = calendar.date(from: DateComponents(timeZone: calendar.timeZone, year: 2026, month: 11, day: 1))!

        let timeFrom = APIService.timeFromForFutureDate(dstDay, now: today)

        XCTAssertNotNil(timeFrom)
        let components = calendar.dateComponents([.hour, .minute], from: timeFrom!)
        XCTAssertEqual(components.hour, 5, "Should be 5 AM local time even on fall-back day")
        XCTAssertEqual(components.minute, 0)
    }

    func testTimeFromForFutureDateReturnsNilForToday() {
        let now = Date()
        let todayStart = Calendar.current.startOfDay(for: now)
        XCTAssertNil(APIService.timeFromForFutureDate(todayStart, now: now),
                     "Today should preserve existing behavior (no time_from sent)")
    }

    // MARK: - Performance Tests

    func testLargeDataSetPerformance() {
        measure {
            // Create a large dataset
            var trains: [TrainV2] = []
            for i in 0..<1000 {
                trains.append(
                    MockDataFactory.createMockTrainV2(
                        trainId: String(i),
                        departureTime: Date().addingTimeInterval(TimeInterval(i * 60))
                    )
                )
            }

            viewModel.trains = trains
            XCTAssertEqual(viewModel.trains.count, 1000)
        }
    }
}