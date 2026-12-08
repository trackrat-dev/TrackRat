import SwiftUI

struct TrainListView: View {
    @EnvironmentObject private var appState: AppState
    @StateObject private var viewModel: TrainListViewModel
    @ObservedObject private var alertService = AlertSubscriptionService.shared
    // Configuration constants
    private static let DELAY_THRESHOLD_MINUTES = 6

    // Station info passed via init for guaranteed first-frame availability
    private let destination: String
    private let departureStationCode: String

    // Computed from init parameter to avoid layout shift
    private var departureName: String {
        Stations.displayName(for: departureStationCode)
    }

    private var effectiveSystems: Set<TrainSystem> {
        Stations.effectiveSystems(
            selected: appState.selectedSystems,
            fromStationCode: departureStationCode,
            toStationCode: Stations.getStationCode(destination) ?? ""
        )
    }

    // PERFORMANCE: Track visibility to prevent polling when view is not visible
    @State private var isViewVisible = false

    // Date selection for future schedules
    @State private var selectedDate: Date = Date()
    @State private var showDatePicker: Bool = false
    @State private var feedbackRequest: FeedbackSheetRequest?

    /// Check if viewing a future date (not today)
    private var isFutureDate: Bool {
        !Calendar.current.isDateInToday(selectedDate)
    }

    init(destination: String, departureStationCode: String) {
        self.destination = destination
        self.departureStationCode = departureStationCode
        self._viewModel = StateObject(wrappedValue: TrainListViewModel())
    }
    
    var body: some View {
        VStack(spacing: 0) {
            // Fixed header - replaces system navigation bar to avoid layout shift
            HStack {
                // Back button
                Button {
                    if !appState.navigationPath.isEmpty {
                        appState.navigationPath.removeLast()
                    }
                } label: {
                    Image(systemName: "chevron.left")
                        .font(TrackRatTheme.IconSize.small)
                        .foregroundColor(.white)
                        .frame(minWidth: 44, minHeight: 44)
                }
                .buttonStyle(.plain)

                Spacer()

                // Center title
                VStack(spacing: 2) {
                    Text(destination)
                        .font(TrackRatTheme.Typography.title3)
                        .foregroundColor(.white)
                        .lineLimit(1)
                        .minimumScaleFactor(0.7)
                    if !departureName.isEmpty {
                        Text("from \(departureName)")
                            .font(.caption2)
                            .foregroundColor(.white.opacity(0.8))
                            .lineLimit(1)
                            .minimumScaleFactor(0.7)
                    }
                }

                Spacer()

                // Close button
                Button("Close") {
                    appState.navigationPath = NavigationPath()
                }
                .buttonStyle(.plain)
                .foregroundColor(.white)
                .font(.body)
                .frame(height: 44)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 8)

            // Action buttons row - hidden for multi-trip transfer searches
            // where results span multiple routes
            if !viewModel.isTransferSearch {
                HStack(spacing: 12) {
                    // Route alerts button
                    if let destinationCode = Stations.getStationCode(destination) {
                        let ds = viewModel.trains.first?.dataSource ?? appState.selectedSystems.first?.rawValue ?? "NJT"
                        let lineId: String? = ds == "SUBWAY" ? nil : RouteTopology.routeContaining(from: departureStationCode, to: destinationCode, dataSource: ds)?.id
                        let routeContext = RouteStatusContext(
                            dataSource: ds,
                            lineId: lineId,
                            fromStationCode: departureStationCode,
                            toStationCode: destinationCode
                        )
                        let hasActiveAlert = !alertService.subscriptions(for: routeContext).isEmpty
                        Button {
                            appState.pendingRouteStatus = routeContext
                        } label: {
                            HStack(spacing: 6) {
                                Image(systemName: "bell.badge")
                                    .font(.subheadline)
                                Text("Route Alerts")
                                    .font(.subheadline)
                            }
                            .foregroundColor(.white.opacity(0.8))
                            .padding(.horizontal, 14)
                            .padding(.vertical, 8)
                            .background(Capsule().fill(hasActiveAlert ? Color.orange.opacity(0.15) : Color.white.opacity(0.12)))
                            .overlay(Capsule().stroke(hasActiveAlert ? Color.orange.opacity(0.6) : Color.clear, lineWidth: 1.5))
                        }
                        .buttonStyle(.plain)
                    }

                    // Schedule picker - Pro feature
                    Button {
                        showDatePicker = true
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: "calendar")
                                .font(.subheadline)
                            Text("Schedules")
                                .font(.subheadline)
                        }
                        .foregroundColor(.white.opacity(0.8))
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(Capsule().fill(Color.white.opacity(0.12)))
                    }
                    .buttonStyle(.plain)
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 8)
            }

            // Scrollable content
            ScrollView {
                LazyVStack(spacing: 16) {
                    if viewModel.isLoading || (!viewModel.hasStartedLoading && viewModel.trains.isEmpty && viewModel.transferTrips.isEmpty) {
                        TrackRatLoadingView(message: "Finding your trains...")
                            .frame(maxWidth: .infinity, minHeight: 200)
                    } else if let error = viewModel.error {
                        ErrorView(message: error) {
                            Task {
                                await viewModel.loadTrains(
                                    destination: destination,
                                    fromStationCode: departureStationCode,
                                    date: selectedDate,
                                    selectedSystems: effectiveSystems
                                )
                            }
                        }
                    } else if viewModel.trains.isEmpty && viewModel.transferTrips.isEmpty {
                        if !viewModel.hasDirectRoute {
                            NoDirectRouteView(
                                fromName: departureName,
                                toName: destination
                            )
                        } else {
                            EmptyStateView(message: isFutureDate ? "No scheduled trains for this day" : "No trains found")
                        }
                    } else {
                        // Schedule info banner for future dates
                        if isFutureDate {
                            ScheduleInfoBanner(date: selectedDate)
                        }

                        if viewModel.isTransferSearch {
                            // Transfer results
                            TransferSearchBanner()

                            ForEach(viewModel.transferTrips) { trip in
                                TransferTripCard(
                                    trip: trip,
                                    onTap: {
                                        appState.selectedTrip = trip
                                        appState.pendingNavigation = .tripDetails
                                    }
                                )
                            }
                        } else {
                            // Direct results (existing behavior)
                            // Route summary - only for today - Pro feature
                            if !isFutureDate,
                               !departureStationCode.isEmpty,
                               let destinationCode = Stations.getStationCode(destination) {
                                OperationsSummaryView(
                                    scope: .route,
                                    fromStation: departureStationCode,
                                    toStation: destinationCode,
                                    isExpandable: true,
                                    onTrainTap: { selectedTrainId in
                                        appState.navigationPath.append(
                                            NavigationDestination.trainDetailsFlexible(
                                                trainNumber: selectedTrainId,
                                                fromStation: departureStationCode,
                                                journeyDate: nil,
                                                dataSource: nil
                                            )
                                        )
                                    }
                                )
                                .padding(.bottom, 4)
                            }

                            ForEach(viewModel.trains) { train in
                                TrainCard(
                                    train: train,
                                    destination: destination,
                                    departureStationCode: departureStationCode,
                                    isFutureDate: isFutureDate,
                                    onTap: {
                                        appState.currentTrainId = train.id
                                        appState.currentTrain = train

                                        if let destinationCode = Stations.getStationCode(destination) {
                                            appState.selectedRoute = TripPair(
                                                departureCode: departureStationCode,
                                                departureName: departureName,
                                                destinationCode: destinationCode,
                                                destinationName: destination,
                                                lastUsed: Date(),
                                                isFavorite: false
                                            )
                                        }

                                        appState.pendingNavigation = .trainDetailsFlexible(
                                            trainNumber: train.trainId,
                                            fromStation: departureStationCode.isEmpty ? nil : departureStationCode,
                                            journeyDate: train.journeyDate,
                                            dataSource: train.dataSource
                                        )
                                    },
                                    isExpress: viewModel.expressTrainIds.contains(train.trainId)
                                )
                            }
                        }
                    }

                    // Feedback button at bottom of content
                    if !viewModel.trains.isEmpty || !viewModel.transferTrips.isEmpty {
                        FeedbackButton(
                            screen: "train_list",
                            trainId: nil,
                            originCode: departureStationCode,
                            destinationCode: Stations.getStationCode(destination),
                            onRequest: { feedbackRequest = $0 }
                        )
                        .padding(.top, 8)
                    }

                    // Add spacer at bottom for better scrolling
                    Spacer(minLength: 50)
                }
                .padding()
            }
        }
        .navigationBarHidden(true)
        .task(id: selectedDate) {
            // Load trains when date changes
            await viewModel.loadTrains(
                destination: destination,
                fromStationCode: departureStationCode,
                date: selectedDate,
                selectedSystems: effectiveSystems
            )
            // One early re-fetch for today's NJT boards, timed from the load's
            // own response rather than from when the view appeared.
            guard !isFutureDate, let delay = viewModel.followUpRefreshDelay else { return }
            try? await Task.sleep(for: delay)
            guard !Task.isCancelled else { return }
            await viewModel.refreshTrains(date: selectedDate, selectedSystems: effectiveSystems)
        }
        .task(id: isViewVisible) {
            // Auto-refresh task that cancels automatically when view disappears
            // Only auto-refresh for today (real-time data)
            guard isViewVisible, !isFutureDate else { return }
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(30))
                guard !Task.isCancelled, isViewVisible, !isFutureDate else { break }
                await viewModel.refreshTrains(date: selectedDate, selectedSystems: effectiveSystems)
            }
        }
        .sheet(isPresented: $showDatePicker) {
            DateSelectorSheet(selectedDate: $selectedDate)
        }
        .feedbackSheet(request: $feedbackRequest)
        .onAppear {
            isViewVisible = true

            // Record journey search for Rat Sense
            if let toCode = Stations.getStationCode(destination) {
                RatSenseService.shared.recordJourneySearch(from: departureStationCode, to: toCode)
            }

            // Set the route for immediate blue line drawing on map
            if let destinationCode = Stations.getStationCode(destination) {
                appState.selectedRoute = TripPair(
                    departureCode: departureStationCode,
                    departureName: departureName,
                    destinationCode: destinationCode,
                    destinationName: destination,
                    lastUsed: Date(),
                    isFavorite: false
                )
            }
        }
        .onDisappear {
            // PERFORMANCE: Stop polling when view is not visible
            isViewVisible = false
        }
    }
}

// MARK: - Schedule Info Banner
/// Banner shown when viewing future day schedules
struct ScheduleInfoBanner: View {
    let date: Date

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "calendar")
                .foregroundColor(.white.opacity(0.6))
            Text("Scheduled times for \(date.formatted(.dateTime.weekday(.wide)))")
                .font(.subheadline)
                .foregroundColor(.white.opacity(0.7))
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.08))
        .cornerRadius(8)
    }
}

// MARK: - Train Card
struct TrainCard: View {
    @EnvironmentObject private var appState: AppState
    let train: TrainV2
    let destination: String
    let departureStationCode: String
    var isFutureDate: Bool = false
    let onTap: () -> Void
    let isExpress: Bool

    // Configuration constants
    private static let DELAY_THRESHOLD_MINUTES = 3

    private var isScheduledOnly: Bool {
        return train.observationType == "SCHEDULED"
    }
    
    /// Check if train is cancelled
    private var isCancelled: Bool {
        return train.isCancelled
    }
    
    /// Check if train is boarding at origin.
    /// Uses client-side track+time detection (isBoardingAtStation) which is resilient
    /// to backend at_station_code gaps from the JourneyProgress optimization path.
    private var isBoardingAtOrigin: Bool {
        // Don't show boarding for scheduled-only trains
        // isBoardingAtStation already checks track != nil and !hasDepartedStation
        return !isScheduledOnly &&
               train.isBoardingAtStation(departureStationCode) &&
               train.isDepartingSoon(fromStationCode: departureStationCode, withinMinutes: 11)
    }

    /// Check if train has already departed from origin
    private var hasDeparted: Bool {
        return train.hasAlreadyDeparted(fromStationCode: departureStationCode)
    }
    
    private var departureTime: String {
        return train.getFormattedDepartureTime(fromStationCode: departureStationCode)
    }

    private var arrivalTime: String {
        // For V2, we show arrival time if available (best available: actual > updated > scheduled)
        // PERFORMANCE: Use cached static formatter instead of creating new one each call
        if let time = train.arrival?.actualTime ?? train.arrival?.updatedTime ?? train.arrival?.scheduledTime {
            return DateFormatter.easternTimeShort.string(from: time)
        }
        return "--:--"
    }

    /// Departure delay text (e.g., "+8m") if delay >= threshold
    private var departureDelayText: String? {
        let delay = train.delayMinutes
        guard delay >= TrainCard.DELAY_THRESHOLD_MINUTES else { return nil }
        return "+\(delay)m"
    }

    /// Arrival delay text (e.g., "+12m") if delay >= threshold
    private var arrivalDelayText: String? {
        guard let arrivalDelay = train.arrival?.delayMinutes,
              arrivalDelay >= TrainCard.DELAY_THRESHOLD_MINUTES else { return nil }
        return "+\(arrivalDelay)m"
    }
    
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            // Train header
            HStack {
                if isBoardingAtOrigin && !isCancelled {
                    Image(systemName: "circle.fill")
                        .foregroundColor(.white)
                        .font(.caption)
                }

                HStack(spacing: 6) {
                    if train.dataSource == "SUBWAY" {
                        SubwayLineChips(
                            lines: [SubwayLines.displayBullet(forLineCode: train.line.code)],
                            size: 20
                        )
                        .opacity(isCancelled || hasDeparted ? 0.5 : 1.0)
                    }

                    Text(train.displayDestination)
                        .font(.headline)
                        .foregroundColor(isCancelled || hasDeparted ? .black.opacity(0.5) : (isBoardingAtOrigin ? .white : .black))
                        .strikethrough(isCancelled)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)

                    if isExpress {
                        Image(systemName: "bolt.fill")
                            .font(.caption)
                            .foregroundColor(isCancelled || hasDeparted ? .black.opacity(0.5) : (isBoardingAtOrigin ? .white : .orange))
                    }
                }

                Spacer()

                HStack(spacing: 2) {
                    Text(departureTime)
                        .font(.subheadline)
                        .foregroundColor(isCancelled || hasDeparted ? .black.opacity(0.5) : (isBoardingAtOrigin ? .white.opacity(0.9) : .black.opacity(0.7)))

                    if let depDelay = departureDelayText, !isCancelled && !hasDeparted {
                        Text(depDelay)
                            .font(.caption)
                            .foregroundColor(isBoardingAtOrigin ? .white : .orange)
                    }

                    Text(" → ")
                        .font(.subheadline)
                        .foregroundColor(isCancelled || hasDeparted ? .black.opacity(0.5) : (isBoardingAtOrigin ? .white.opacity(0.9) : .black.opacity(0.7)))

                    Text(arrivalTime)
                        .font(.subheadline)
                        .foregroundColor(isCancelled || hasDeparted ? .black.opacity(0.5) : (isBoardingAtOrigin ? .white.opacity(0.9) : .black.opacity(0.7)))

                    if let arrDelay = arrivalDelayText, !isCancelled && !hasDeparted {
                        Text(arrDelay)
                            .font(.caption)
                            .foregroundColor(isBoardingAtOrigin ? .white : .orange)
                    }
                }
                .fixedSize(horizontal: true, vertical: false)
            }

            // Train length and how full it is, right-aligned directly under the
            // times (the negative padding closes most of the card's 12pt row gap)
            if appState.showSeatEstimates, !isCancelled, !hasDeparted,
               let crowdingLine = train.crowdingLine {
                Text(crowdingLine)
                    .font(.caption)
                    .foregroundColor(isBoardingAtOrigin ? .white.opacity(0.9) : .black.opacity(0.6))
                    .multilineTextAlignment(.trailing)
                    .frame(maxWidth: .infinity, alignment: .trailing)
                    .padding(.top, -8)
            }

            // Show cancellation or departed status
            if isCancelled {
                Text("Cancelled")
                    .font(.caption)
                    .foregroundColor(.red.opacity(0.8))
                    .fontWeight(.medium)
            } else if hasDeparted {
                Text("Departed")
                    .font(.caption)
                    .foregroundColor(Color.black.opacity(0.5))
            }

            // Track and status - only show for boarding trains at origin
            if !isCancelled && isBoardingAtOrigin,
               let track = train.track {
                Label("Boarding on Track \(track)", systemImage: "tram.fill")
                    .font(.subheadline)
                    .foregroundColor(.white)
                    .fontWeight(.medium)
            }
        }
        .padding()
        .background(
            isBoardingAtOrigin ? Color.orange.opacity(0.9) : Color.white.opacity(0.9)
        )
        .cornerRadius(TrackRatTheme.CornerRadius.lg)
        .trackRatShadow()
        .opacity(hasDeparted ? 0.7 : 1.0)
        .onTapGesture {
            onTap()
        }
    }
}

// MARK: - StatusV2 Badge
// MARK: - View Model
@MainActor
class TrainListViewModel: ObservableObject {
    @Published var trains: [TrainV2] = []
    @Published var transferTrips: [TripOption] = []
    @Published var isTransferSearch = false
    @Published var isLoading = false
    @Published var hasStartedLoading = false
    @Published var error: String?
    @Published private(set) var expressTrainIds: Set<String> = []
    @Published var hasDirectRoute: Bool = true

    private var currentDestination: String?
    private var currentFromStationCode: String?

    /// How long after a load to re-fetch once more, or nil when the list needs
    /// no early re-fetch. Only NJT gets one: the backend answers an NJT search
    /// before its own refresh of the station board lands, so what that refresh
    /// brought in (crowding, tracks, newly observed trains) would otherwise
    /// wait for the next 30-second poll. No other system refreshes that way.
    var followUpRefreshDelay: Duration? {
        let showsNJT = trains.contains { $0.dataSource == "NJT" }
            || transferTrips.contains { $0.legs.contains { $0.dataSource == "NJT" } }
        return showsNJT ? .seconds(5) : nil
    }

    // MARK: - Express Train Identification
    
    /// Identify express trains using 15% faster travel time threshold
    func identifyExpressTrains() -> Set<String> {
        var expressTrains = Set<String>()
        
        // Group trains by class (NJ Transit vs Amtrak)
        let trainsByClass = Dictionary(grouping: trains) { $0.trainClass }
        
        for (_, trainsInClass) in trainsByClass {
            // Calculate travel time for each train in this class
            let trainsWithTimes = trainsInClass.compactMap { train -> (train: TrainV2, travelTime: TimeInterval)? in
                let travelTime = train.getTravelTime()
                return travelTime > 0 ? (train, travelTime) : nil
            }
            
            // Skip if no trains with valid travel time data
            guard !trainsWithTimes.isEmpty else { continue }
            
            // Find the train with the maximum travel time
            let maxTravelTime = trainsWithTimes.map { $0.travelTime }.max() ?? 0
            
            // Calculate 15% threshold (15% faster = 85% of max time)
            let threshold = maxTravelTime * 0.85
            
            // Identify express trains (15% or more faster)
            for (train, travelTime) in trainsWithTimes {
                if travelTime <= threshold {
                    expressTrains.insert(train.trainId)
                }
            }
        }
        
        return expressTrains
    }
    
    private func sortTrainsByDepartureTime(_ trains: [TrainV2], fromStationCode: String) -> [TrainV2] {
        return trains.sorted { train1, train2 in
            let time1 = train1.getDepartureTime(fromStationCode: fromStationCode) ?? Date.distantFuture
            let time2 = train2.getDepartureTime(fromStationCode: fromStationCode) ?? Date.distantFuture
            return time1 < time2
        }
    }

    /// Drop trains outside the "next 6 hours" live-board window. Skipped for
    /// future dates — on those days every train is >6 h from wall-clock now,
    /// so the filter would wipe the entire response.
    func filterUpcomingTrains(_ trains: [TrainV2], fromStationCode: String, date: Date) -> [TrainV2] {
        guard Calendar.current.isDateInToday(date) else { return trains }

        let sixHoursFromNow = Date().addingTimeInterval(6 * 60 * 60)
        return trains.filter { train in
            if let minutesAgo = train.minutesSinceDeparture(fromStationCode: fromStationCode) {
                return minutesAgo <= 10
            }
            let departureTime = train.getDepartureTime(fromStationCode: fromStationCode) ?? Date.distantFuture
            return departureTime <= sixHoursFromNow
        }
    }
    
    @MainActor
    init() {}

    private var currentDate: Date?

    private var currentSelectedSystems: Set<TrainSystem>?

    func loadTrains(destination: String, fromStationCode: String, date: Date = Date(), selectedSystems: Set<TrainSystem>? = nil) async {
        self.currentDestination = destination
        self.currentFromStationCode = fromStationCode
        self.currentDate = date
        self.currentSelectedSystems = selectedSystems

        hasStartedLoading = true
        error = nil

        guard let toStationCode = Stations.getStationCode(destination) else {
            self.error = "Invalid destination station code for: \(destination)"
            self.isLoading = false
            return
        }

        let systems = selectedSystems ?? []

        // Cache hit: render instantly, then silently refresh in-place. No spinner flash.
        if let cached = Prefetcher.shared.cachedTrips(from: fromStationCode, to: toStationCode, date: date, systems: systems) {
            applyTrips(cached, fromStationCode: fromStationCode, date: date, detectBoardingChange: false)
            warmTopTrainDetails(fromStationCode: fromStationCode, date: date)
            do {
                let fresh = try await Prefetcher.shared.fetchTrips(from: fromStationCode, to: toStationCode, date: date, systems: systems)
                applyTrips(fresh, fromStationCode: fromStationCode, date: date, detectBoardingChange: true)
                warmTopTrainDetails(fromStationCode: fromStationCode, date: date)
            } catch {
                print("TrainListViewModel: silent refresh after cache hit failed: \(error.localizedDescription)")
            }
            return
        }

        // Cold path: show spinner, fetch, render.
        isLoading = true
        do {
            let fetched = try await Prefetcher.shared.fetchTrips(from: fromStationCode, to: toStationCode, date: date, systems: systems)
            applyTrips(fetched, fromStationCode: fromStationCode, date: date, detectBoardingChange: false)
            warmTopTrainDetails(fromStationCode: fromStationCode, date: date)
        } catch {
            self.error = error.localizedDescription
        }
        isLoading = false
    }

    func refreshTrains(date: Date = Date(), selectedSystems: Set<TrainSystem>? = nil) async {
        guard let destination = currentDestination,
              let fromStationCode = currentFromStationCode,
              let toStationCode = Stations.getStationCode(destination) else {
            return
        }

        let systems = selectedSystems ?? currentSelectedSystems ?? []

        do {
            let fetched = try await Prefetcher.shared.fetchTrips(from: fromStationCode, to: toStationCode, date: date, systems: systems)
            self.error = nil
            applyTrips(fetched, fromStationCode: fromStationCode, date: date, detectBoardingChange: true)
            // Intentionally no top-train detail prefetch on the 30s poll: the age gate
            // would mostly dedupe but every cycle past TTL would re-fan-out detail calls.
        } catch {
            print("TrainListViewModel: Silent refresh failed: \(error.localizedDescription)")
        }
    }

    /// Single source of truth for translating fetched trips into view state. Used by both
    /// the cache-hit and network paths to keep state transitions consistent.
    private func applyTrips(_ fetched: [TripOption], fromStationCode: String, date: Date, detectBoardingChange: Bool) {
        let hasTransfers = fetched.contains { !$0.isDirect }
        hasDirectRoute = !hasTransfers || fetched.contains { $0.isDirect }

        if hasTransfers {
            let uniqueTrips = Array(Dictionary(grouping: fetched, by: \.id).compactMapValues(\.first).values)
                .sorted { $0.departureTime < $1.departureTime }
            transferTrips = uniqueTrips
            trains = []
            isTransferSearch = true
        } else {
            let fetchedTrains = fetched.compactMap { $0.asTrainV2() }
            let filteredTrains = filterUpcomingTrains(fetchedTrains, fromStationCode: fromStationCode, date: date)
            let uniqueTrains = Array(Dictionary(grouping: filteredTrains, by: \.id).compactMapValues(\.first).values)
            let newTrains = sortTrainsByDepartureTime(uniqueTrains, fromStationCode: fromStationCode)

            if detectBoardingChange {
                for train in trains {
                    if let newTrain = newTrains.first(where: { $0.id == train.id }),
                       !train.isBoardingAtStation(fromStationCode),
                       newTrain.isBoardingAtStation(fromStationCode) {
                        UINotificationFeedbackGenerator().notificationOccurred(.warning)
                    }
                }
            }

            trains = newTrains
            transferTrips = []
            isTransferSearch = false
            expressTrainIds = identifyExpressTrains()
        }
    }

    private func warmTopTrainDetails(fromStationCode: String, date: Date) {
        for train in trains.prefix(2) {
            Prefetcher.shared.prefetchTrainDetails(
                trainNumber: train.trainId,
                fromStation: fromStationCode,
                date: train.journeyDate ?? date,
                dataSource: train.dataSource
            )
        }
    }
}

// MARK: - Transfer Search Banner
struct TransferSearchBanner: View {
    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "arrow.triangle.swap")
                .foregroundColor(.white.opacity(0.6))
            Text("No direct service — showing connections with 1 transfer")
                .font(.subheadline)
                .foregroundColor(.white.opacity(0.7))
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.08))
        .cornerRadius(8)
    }
}

// MARK: - Transfer Trip Card
struct TransferTripCard: View {
    let trip: TripOption
    let onTap: () -> Void

    private func timeString(_ date: Date) -> String {
        DateFormatter.easternTimeShort.string(from: date)
    }

    var body: some View {
        if trip.legs.count >= 2, !trip.transfers.isEmpty {
            Button(action: onTap) {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(Array(trip.legs.enumerated()), id: \.element.id) { index, leg in
                    LegRow(leg: leg, label: "\(index + 1)")

                    if index < trip.transfers.count {
                        let transfer = trip.transfers[index]
                        HStack(spacing: 8) {
                            VStack(spacing: 0) {
                                Rectangle()
                                    .fill(Color.black.opacity(0.15))
                                    .frame(width: 2, height: 8)
                                Image(systemName: transfer.sameStation ? "arrow.down" : "figure.walk")
                                    .font(.caption2)
                                    .foregroundColor(.black.opacity(0.4))
                                Rectangle()
                                    .fill(Color.black.opacity(0.15))
                                    .frame(width: 2, height: 8)
                            }
                            .frame(width: 24)

                            Text(transfer.walkDescription)
                                .font(.caption)
                                .foregroundColor(.black.opacity(0.45))

                            if !transfer.sameStation {
                                Text("at \(transfer.toStation.name)")
                                    .font(.caption)
                                    .foregroundColor(.black.opacity(0.35))
                                    .lineLimit(1)
                            }

                            Spacer()
                        }
                        .padding(.leading, 16)
                        .padding(.vertical, 2)
                    }
                }

                // Trip summary footer
                HStack {
                    Text(trip.durationDisplay)
                        .font(.caption)
                        .fontWeight(.medium)
                        .foregroundColor(.black.opacity(0.6))

                    Spacer()

                    Text("\(timeString(trip.departureTime)) → \(timeString(trip.arrivalTime))")
                        .font(.caption)
                        .foregroundColor(.black.opacity(0.5))
                }
                .padding(.horizontal, 16)
                .padding(.top, 8)
                .padding(.bottom, 4)
            }
            .padding(.vertical, 12)
            .background(Color.white.opacity(0.9))
            .cornerRadius(TrackRatTheme.CornerRadius.lg)
            .trackRatShadow()
            }
            .buttonStyle(.plain)
        }
    }
}

// MARK: - Leg Row (inside TransferTripCard)
private struct LegRow: View {
    let leg: TripLeg
    let label: String

    private var departureTime: String {
        let time = leg.boarding.updatedTime ?? leg.boarding.scheduledTime
        return time.map { DateFormatter.easternTimeShort.string(from: $0) } ?? "--:--"
    }

    private var arrivalTime: String {
        let time = leg.alighting.updatedTime ?? leg.alighting.scheduledTime
        return time.map { DateFormatter.easternTimeShort.string(from: $0) } ?? "--:--"
    }

    private var lineColor: Color {
        Color(hex: leg.line.color)
    }

    var body: some View {
        HStack(spacing: 10) {
            // Line color indicator
            RoundedRectangle(cornerRadius: 2)
                .fill(lineColor)
                .frame(width: 4, height: 36)

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 4) {
                    Text(leg.line.name)
                        .font(.subheadline)
                        .fontWeight(.medium)
                        .foregroundColor(.black)
                        .lineLimit(1)

                    if leg.isCancelled {
                        Text("Cancelled")
                            .font(.caption2)
                            .foregroundColor(.red)
                    }
                }

                Text("\(leg.boarding.name) → \(leg.alighting.name)")
                    .font(.caption)
                    .foregroundColor(.black.opacity(0.5))
                    .lineLimit(1)
            }

            Spacer()

            Text("\(departureTime) → \(arrivalTime)")
                .font(.caption)
                .foregroundColor(.black.opacity(0.6))
                .fixedSize(horizontal: true, vertical: false)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 6)
    }
}

// MARK: - Helper Views
struct ErrorView: View {
    let message: String
    let retry: () -> Void
    
    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: "exclamationmark.triangle")
                .font(.largeTitle)
                .foregroundColor(.red)
            
            Text(message)
                .multilineTextAlignment(.center)
                .foregroundColor(.white)
            
            Button {
                retry()
            } label: {
                Text("Retry")
                    .foregroundColor(.white)
            }
            .buttonStyle(.borderedProminent)
            .tint(TrackRatTheme.Colors.accent)
        }
        .padding()
        .frame(maxWidth: .infinity)
    }
}

struct EmptyStateView: View {
    let message: String

    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: "tram")
                .font(.largeTitle)
                .foregroundColor(.white.opacity(0.5))

            Text(message)
                .foregroundColor(.white.opacity(0.7))
        }
        .padding()
        .frame(maxWidth: .infinity, minHeight: 200)
    }
}

struct NoDirectRouteView: View {
    let fromName: String
    let toName: String
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 20) {
            Image(systemName: "arrow.triangle.branch")
                .font(.system(size: 40))
                .foregroundColor(.orange)

            Text("No Direct Route")
                .font(.title3.bold())
                .foregroundColor(.white)

            Text("We couldn't find a connection between **\(fromName)** and **\(toName)**.\n\nTry searching a different route.")
                .multilineTextAlignment(.center)
                .foregroundColor(.white.opacity(0.7))
                .font(.subheadline)
                .padding(.horizontal, 16)

            Button {
                dismiss()
            } label: {
                Label("Search a different route", systemImage: "magnifyingglass")
                    .font(.subheadline.weight(.medium))
            }
            .buttonStyle(.borderedProminent)
            .tint(.orange)

            // Route alerts tip
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: "lightbulb.fill")
                    .foregroundColor(.yellow)
                    .font(.subheadline)
                Text("To get route alerts for a trip with transfers, subscribe to each leg individually.")
                    .font(.caption)
                    .foregroundColor(.white.opacity(0.6))
            }
            .padding(12)
            .background(.white.opacity(0.06))
            .cornerRadius(10)
            .padding(.horizontal, 16)
        }
        .padding()
        .frame(maxWidth: .infinity, minHeight: 200)
    }
}

#Preview {
    NavigationStack {
        TrainListView(destination: "Newark Penn Station", departureStationCode: "NY")
            .environmentObject(AppState())
    }
}
