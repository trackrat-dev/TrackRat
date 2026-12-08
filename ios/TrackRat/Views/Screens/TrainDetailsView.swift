import SwiftUI
import ActivityKit

struct TrainDetailsView: View {
    @EnvironmentObject private var appState: AppState
    @Environment(\.dismiss) private var dismiss
    @StateObject private var viewModel: TrainDetailsViewModel
    @ObservedObject private var liveActivityService = LiveActivityService.shared
    @ObservedObject private var alertService = AlertSubscriptionService.shared
    // PERFORMANCE: Track visibility to prevent polling when view is not visible
    @State private var isViewVisible = false
    @State private var feedbackRequest: FeedbackSheetRequest?

    let trainId: Int  // Keep for backwards compatibility
    let isSheet: Bool

    /// Mutable subscription for inline configuration (nil when opened without alert context).
    @State private var alertSubscription: RouteAlertSubscription?
    private let onAlertSave: ((RouteAlertSubscription) -> Void)?

    // Legacy initializer for database ID
    init(trainId: Int, isSheet: Bool = false) {
        self.trainId = trainId
        self.isSheet = isSheet
        let VModel = TrainDetailsViewModel(trainId: trainId)
        self._viewModel = StateObject(wrappedValue: VModel)
        self._alertSubscription = State(initialValue: nil)
        self.onAlertSave = nil
    }

    // New initializer for train number
    init(trainNumber: String, fromStation: String? = nil, journeyDate: Date? = nil, dataSource: String? = nil, isSheet: Bool = false) {
        self.trainId = 0  // Not used for train number based initialization
        self.isSheet = isSheet
        let VModel = TrainDetailsViewModel(
            databaseId: nil,
            trainNumber: trainNumber,
            fromStationCode: fromStation,
            journeyDate: journeyDate,
            dataSource: dataSource
        )
        self._viewModel = StateObject(wrappedValue: VModel)
        self._alertSubscription = State(initialValue: nil)
        self.onAlertSave = nil
    }

    // Initializer with alert subscription for inline configuration
    init(trainNumber: String, dataSource: String, isSheet: Bool = false, subscription: RouteAlertSubscription, onSave: @escaping (RouteAlertSubscription) -> Void) {
        self.trainId = 0
        self.isSheet = isSheet
        let VModel = TrainDetailsViewModel(
            databaseId: nil,
            trainNumber: trainNumber,
            fromStationCode: nil,
            journeyDate: nil,
            dataSource: dataSource
        )
        self._viewModel = StateObject(wrappedValue: VModel)
        self._alertSubscription = State(initialValue: subscription)
        self.onAlertSave = onSave
    }

    private var trainNavigationTitle: String {
        guard let train = viewModel.train else { return "Loading..." }
        return train.displayDestination
    }

    @ViewBuilder
    private var trainTitleAccessory: some View {
        if let train = viewModel.train, train.dataSource == "SUBWAY" {
            SubwayLineChips(
                lines: [SubwayLines.displayBullet(forLineCode: train.line.code)],
                size: 22
            )
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            // Fixed header - replaces system navigation bar to avoid layout shift
            TrackRatNavigationHeader(
                // PATH and PATCO trains display destination instead of synthetic train ID
                title: trainNavigationTitle,
                showBackButton: !isSheet,
                showCloseButton: false,
                titleAccessory: { trainTitleAccessory },
                trailingContent: {
                    HStack(alignment: .center, spacing: 12) {
                        if let train = viewModel.train,
                           let originCode = appState.departureStationCode,
                           !originCode.isEmpty {
                            ShareButton(
                                train: train,
                                fromStationCode: appState.departureStationCode,
                                destinationName: appState.selectedDestination
                            )
                        }

                        Button("Close") {
                            if isSheet {
                                dismiss()
                            } else {
                                appState.navigationPath = NavigationPath()
                            }
                        }
                        .font(.body)
                        .fontWeight(.medium)
                        .foregroundColor(.white)
                        .buttonStyle(.plain)
                    }
                }
            )

            // Action buttons row
            if let train = viewModel.train {
                HStack(spacing: 12) {
                    // Route alerts button
                    if let destCode = appState.destinationStationCode,
                       !destCode.isEmpty,
                       let originCode = appState.departureStationCode,
                       !originCode.isEmpty {
                        let ds = train.dataSource
                        let lineId: String? = ds == "SUBWAY" ? nil : RouteTopology.routeContaining(from: originCode, to: destCode, dataSource: ds)?.id
                        let routeContext = RouteStatusContext(
                            dataSource: ds,
                            lineId: lineId,
                            fromStationCode: originCode,
                            toStationCode: destCode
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

                    // Get Updates button (Live Activity)
                    if let originCode = appState.departureStationCode,
                       !originCode.isEmpty {
                        let isTracking = liveActivityService.currentActivity?.attributes.matchesTrain(
                            trainId: train.trainId,
                            dataSource: train.dataSource
                        ) ?? false
                        TrackTrainInlineButton(
                            train: train,
                            originCode: originCode,
                            destinationCode: appState.destinationStationCode ?? "",
                            destinationName: appState.selectedDestination,
                            textColor: .white.opacity(0.8),
                            activeLabel: "Stop Updates",
                            inactiveLabel: "Get Updates",
                            font: .subheadline
                        )
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(Capsule().fill(isTracking ? Color.orange.opacity(0.15) : Color.white.opacity(0.12)))
                        .overlay(Capsule().stroke(isTracking ? Color.orange.opacity(0.6) : Color.clear, lineWidth: 1.5))
                    }

                }
                .padding(.horizontal, 16)
                .padding(.bottom, 8)
            }

            // Scrollable content
            ScrollView {
                VStack {
                    if viewModel.isLoading && viewModel.train == nil {
                        TrackRatLoadingView(message: "Loading train details...")
                            .frame(maxWidth: .infinity, minHeight: 400)
                    } else if let error = viewModel.error {
                        ErrorView(message: error) {
                            Task {
                                await viewModel.loadTrainDetails(
                                    fromStationCode: appState.departureStationCode,
                                    toStationCode: appState.destinationStationCode,
                                    selectedDestinationName: appState.selectedDestination
                                )
                            }
                        }
                    } else if let train = viewModel.train {
                        VStack(spacing: 16) {
                            // Refresh is failing (likely offline) — say how old the
                            // data on screen is instead of hiding it. Clears on the
                            // next successful poll.
                            if let staleSince = viewModel.staleDataTimestamp {
                                StaleDataBanner(lastUpdated: staleSince)
                            }

                            // Explain "Train TBD" — scheduled-only NJT/Amtrak trains not yet
                            // seen in the live feed. Self-clears once observationType flips.
                            if train.hasUnconfirmedTrainNumber {
                                ScheduledTrainInfoBanner()
                            }

                            // Train performance summary (similar trains + historical)
                            // Hide after train departs from user's origin station
                            if let originCode = appState.departureStationCode,
                               !train.hasTrainDepartedFromStation(originCode) {
                                TrainStatsSummaryView(
                                    trainId: train.trainId,
                                    fromStation: appState.departureStationCode,
                                    toStation: appState.destinationStationCode,
                                    journeyDate: train.journeyDate,
                                    showDepartureOdds: appState.showDepartureOdds,
                                    onTrainTap: { selectedTrainId in
                                        // Navigate to the selected train's detail view
                                        // Note: dataSource not available from this callback, backend uses two-phase search
                                        appState.navigationPath.append(
                                            NavigationDestination.trainDetailsFlexible(
                                                trainNumber: selectedTrainId,
                                                fromStation: appState.departureStationCode,
                                                journeyDate: nil,
                                                dataSource: nil
                                            )
                                        )
                                    },
                                    prefetchedSummary: viewModel.prefetchedSummary,
                                    prefetchedForecast: viewModel.prefetchedDelayForecast
                                )
                            }

                            CombinedDetailsCard(
                                train: train,
                                selectedDestination: appState.selectedDestination,
                                selectedDestinationCode: appState.destinationStationCode,
                                displayableTrainStops: viewModel.displayableTrainStops,
                                journeyStopRange: viewModel.journeyStopRange,
                                journeyProgressPercentage: viewModel.journeyProgressPercentage,
                                journeyStopsCompleted: viewModel.journeyStopsCompleted,
                                journeyTotalStops: viewModel.journeyTotalStops,
                                isLoadingStops: viewModel.isLoadingStops,
                                prefetchedTrackPrediction: viewModel.prefetchedTrackPrediction,
                                refreshGeneration: viewModel.refreshGeneration,
                                isSheet: isSheet
                            )

                            if let _ = alertSubscription {
                                AlertConfigurationSection(subscription: Binding(
                                    get: { alertSubscription! },
                                    set: { alertSubscription = $0 }
                                ))
                            }
                        }
                        .padding()
                        // Force view recreation when train identity or status changes
                        .id("\(train.id)-\(train.calculateStatus(fromStationCode: appState.departureStationCode ?? "").rawValue)")

                        // Keep the button outside the .id() scope and present
                        // from this view so live refreshes don't dismiss the sheet.
                        FeedbackButton(
                            screen: "train_details",
                            trainId: train.trainId,
                            originCode: appState.departureStationCode,
                            destinationCode: appState.destinationStationCode,
                            onRequest: { feedbackRequest = $0 }
                        )
                        .padding(.horizontal)
                        .padding(.top, 8)
                        .padding(.bottom, 16)
                    }
                } // VStack
            }
        }
        .navigationBarHidden(true)
        .onDisappear {
            if let alertSubscription = alertSubscription {
                onAlertSave?(alertSubscription)
            }
        }
        .task {
            // Check if appState.currentTrain matches this view's train
            // This provides instant display when navigating from the train list
            let existingTrain: TrainV2? = {
                guard let currentTrain = appState.currentTrain else { return nil }
                // Match by trainId (train number)
                if let trainNumber = viewModel.trainNumber,
                   currentTrain.trainId == trainNumber {
                    return currentTrain
                }
                return nil
            }()

            await viewModel.loadTrainDetails(
                fromStationCode: appState.departureStationCode,
                toStationCode: appState.destinationStationCode,
                selectedDestinationName: appState.selectedDestination,
                existingTrain: existingTrain
            )
        }
        .task(id: isViewVisible) {
            // Auto-refresh task that cancels automatically when view disappears
            guard isViewVisible else { return }
            while !Task.isCancelled {
                let interval = viewModel.pollingInterval
                try? await Task.sleep(for: .seconds(interval))
                guard !Task.isCancelled, isViewVisible else { break }

                await viewModel.refreshTrainDetails(
                    fromStationCode: appState.departureStationCode,
                    toStationCode: appState.destinationStationCode,
                    selectedDestinationName: appState.selectedDestination
                )
            }
        }
        .onAppear {
            isViewVisible = true
        }
        .onDisappear {
            isViewVisible = false
        }
        .onChange(of: viewModel.isLoadingStops) { oldValue, newValue in
            // When stops loading completes (true -> false), update appState with full train data
            // This enables instant display when navigating back to this train
            if oldValue == true && newValue == false,
               let train = viewModel.train,
               let stops = train.stops,
               !stops.isEmpty {
                appState.currentTrain = train
            }
        }
        .onChange(of: viewModel.triggerTrackAssignedHaptic) { oldValue, newValue in
            if newValue {
                UINotificationFeedbackGenerator().notificationOccurred(.success)
                DispatchQueue.main.async {
                    viewModel.triggerTrackAssignedHaptic = false
                }
            }
        }
        .feedbackSheet(request: $feedbackRequest)
    }
}

// MARK: - Combined Details Card
struct CombinedDetailsCard: View {
    let train: TrainV2
    let selectedDestination: String?
    let selectedDestinationCode: String?
    @EnvironmentObject private var appState: AppState
    // ViewModel provided properties
    let displayableTrainStops: [StopV2]
    let journeyStopRange: ClosedRange<Int>?
    let journeyProgressPercentage: Int
    let journeyStopsCompleted: Int
    let journeyTotalStops: Int
    let isLoadingStops: Bool
    let prefetchedTrackPrediction: PredictionData?
    /// Counts successful train-details fetches; passed to the track prediction
    /// card so its fetch branch refreshes with the poll instead of freezing on
    /// the first result.
    let refreshGeneration: Int
    /// When true, the parent is shown as a sheet whose NavigationStack does not
    /// register `.stationDetails`, so the long-press → station details modifier
    /// is suppressed to avoid pushing onto a stack that can't render it.
    let isSheet: Bool

    private var departureTime: String {
        let formatter = DateFormatter()
        formatter.timeZone = TimeZone(identifier: "America/New_York")
        formatter.dateFormat = "EEEE, MMMM d 'at' h:mm a"
        
        // Use origin-specific departure time if we have a departure station code
        if let departureStationCode = appState.departureStationCode {
            guard let originDepartureTime = train.getDepartureTime(fromStationCode: departureStationCode) else {
                return "--:--"
            }
            return formatter.string(from: originDepartureTime)
        }
        
        return formatter.string(from: train.departureTime)
    }
        
    // Check if predictions should be shown for the entire journey.
    // Shows predictions when any stop in the journey has a meaningful predicted delay.
    private var shouldShowJourneyPredictions: Bool {
        return displayableTrainStops.contains { stop in
            guard let predictedArrival = stop.predictedArrival,
                  let bestKnown = stop.bestKnownArrival,
                  let samples = stop.predictedArrivalSamples,
                  samples > 0,
                  !stop.hasDepartedStation else {
                return false
            }
            return predictedArrival.timeIntervalSince(bestKnown) > 240
        }
    }
    
    // Helper functions for status display
    private func timeAgo(from date: Date) -> String {
        let now = Date()
        let timeInterval = now.timeIntervalSince(date)
        let minutes = Int(timeInterval / 60)
        
        if minutes < 1 {
            return "just now"
        } else if minutes == 1 {
            return "1 min"
        } else if minutes < 60 {
            return "\(minutes) min"
        } else {
            let hours = minutes / 60
            let remainingMinutes = minutes % 60
            if remainingMinutes == 0 {
                return "\(hours)h"
            } else {
                return "\(hours)h \(remainingMinutes)m"
            }
        }
    }
    
    private func confidenceColor(_ confidence: String) -> Color {
        switch confidence.lowercased() {
        case "high":
            return .green
        case "medium":
            return .orange
        case "low":
            return .red
        default:
            return Color(white: 0.55)
        }
    }
    
    /// Enhanced logic to determine if track predictions should be shown
    private var shouldShowPredictions: Bool {
        // Don't show predictions for cancelled trains
        if train.isCancelled {
            return false
        }
        
        // Don't show predictions if train has departed from user's origin station
        if let originCode = appState.departureStationCode,
           train.hasTrainDepartedFromStation(originCode) {
            return false
        }
        
        // Show predictions only for supported stations when track is not assigned
        return StaticTrackDistributionService.shared.shouldShowPredictions(for: train)
    }
    
    /// Check if train is boarding specifically at the user's origin station
    private var isBoardingAtOrigin: Bool {
        // Subway has no track assignments and no meaningful boarding window
        if train.dataSource == "SUBWAY" {
            return false
        }

        guard let departureCode = appState.departureStationCode else {
            return false
        }

        // Simple track-based boarding detection
        return train.isBoardingAtStation(departureCode)
    }
    
    var body: some View {
        VStack(spacing: 0) {
            // Top section with status info
            VStack(spacing: 0) {
                // Status Display for TrainV2
                VStack(spacing: 12) {
                    // Show CANCELLED banner if train is cancelled
                    let contextStatus = train.calculateStatus(fromStationCode: appState.departureStationCode ?? "")
                    if contextStatus == .cancelled {
                        Text("CANCELLED")
                            .font(.largeTitle)
                            .fontWeight(.bold)
                            .foregroundColor(.white)
                        .padding()
                        .frame(maxWidth: .infinity)
                        .background(Color.red.opacity(0.9))
                        .cornerRadius(TrackRatTheme.CornerRadius.md)
                        .padding(.top, 8)
                    }
                    // Main status with boarding indication
                    else if isBoardingAtOrigin {
                        HStack {
                            Image(systemName: "circle.fill")
                                .foregroundColor(.white)
                                .font(.title2)
                                .symbolEffect(.pulse)
                            
                            if let track = train.track {
                                Text("Boarding on Track \(track)")
                                    .font(.title2)
                                    .fontWeight(.bold)
                                    .foregroundColor(.white)
                            } else {
                                Text("BOARDING")
                                    .font(.title2)
                                    .fontWeight(.bold)
                                    .foregroundColor(.white)
                            }
                        }
                        .padding()
                        .frame(maxWidth: .infinity)
                        .background(Color.orange.opacity(0.9))
                        .cornerRadius(TrackRatTheme.CornerRadius.md)
                        .padding(.top, 8)
                    }
                }
                
                // Track predictions section
                if shouldShowPredictions {
                    SegmentedTrackPredictionView(
                        train: train,
                        isDepartingFromNYPenn: appState.departureStationCode == "NY",
                        prefetchedPredictions: prefetchedTrackPrediction,
                        refreshGeneration: refreshGeneration
                    )
                }

                // Train length and how full it is, with when a live reading was taken
                if appState.showSeatEstimates, !train.isCompleted,
                   train.calculateStatus(fromStationCode: appState.departureStationCode ?? "") != .cancelled,
                   let crowdingLine = train.crowdingLine {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Image(systemName: "person.3.fill")
                            .accessibilityHidden(true)
                        if let observedAt = train.crowding?.observedAt {
                            Text("\(crowdingLine) · as of \(DateFormatter.easternTimeShort.string(from: observedAt))")
                        } else {
                            Text(crowdingLine)
                        }
                    }
                    .font(.subheadline)
                    .foregroundColor(.black.opacity(0.7))
                    .multilineTextAlignment(.center)
                    .frame(maxWidth: .infinity)
                    .padding(.top, 12)
                    .accessibilityElement(children: .combine)
                }
            }
            .padding([.horizontal, .top])

            // Stops section
            VStack(alignment: .leading, spacing: 12) {
                if !displayableTrainStops.isEmpty {
                    JourneyStopList(stops: train.stops ?? [], journeyRange: journeyStopRange) { stop in
                        let isDepartureStop = appState.departureStationCode != nil &&
                            Stations.areEquivalentStations(stop.stationCode, appState.departureStationCode!)
                        StopRowV2(
                            stop: stop,
                            stationDisplayName: Stations.stopDisplayName(
                                stopCode: stop.stationCode,
                                stopName: stop.stationName,
                                pickedOriginCode: appState.departureStationCode,
                                pickedDestinationCode: selectedDestinationCode
                            ),
                            isDestination: selectedDestinationCode != nil &&
                                         Stations.areEquivalentStations(stop.stationCode, selectedDestinationCode!),
                            isDeparture: isDepartureStop,
                            isBoarding: train.isBoardingAtStation(stop.stationCode) && isDepartureStop,
                            boardingTrack: train.isBoardingAtStation(stop.stationCode) && isDepartureStop ? stop.track : nil,
                            train: train,
                            departureStationCode: appState.departureStationCode,
                            shouldShowJourneyPredictions: shouldShowJourneyPredictions
                        )
                        // Long-press a stop to open that station's details. Only wire when
                        // pushed (not presented as a sheet), since sheet contexts use their
                        // own NavigationStack that doesn't register `.stationDetails`.
                        .stationDetailsContextMenu(
                            code: isSheet ? nil : stop.stationCode,
                            path: $appState.navigationPath
                        )
                    }
                } else if isLoadingStops {
                    // Show loading indicator while fetching stops data
                    HStack(spacing: 8) {
                        ProgressView()
                            .scaleEffect(0.8)
                        Text("Loading stops...")
                            .foregroundColor(.black.opacity(0.6))
                            .italic()
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 24)
                } else {
                    Text("No stops information available for this journey segment.")
                        .foregroundColor(.black.opacity(0.6))
                        .italic()
                        .frame(maxWidth: .infinity)
                        .padding()
                }
            }
            .padding()
            
        }
        .background(Color.white.opacity(0.9))
        .cornerRadius(TrackRatTheme.CornerRadius.lg)
        .trackRatShadow()
    }
}

// Note: StatusV2 functionality is now integrated directly into TrainV2 model

// MARK: - Stale Data Banner
/// Shown when the displayed train data couldn't be refreshed (e.g. no cell
/// service after tapping a Live Activity). `Text(_:style: .relative)` keeps
/// the age ticking without a timer; the polling loop keeps retrying and the
/// next successful refresh removes the banner.
struct StaleDataBanner: View {
    let lastUpdated: Date

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: "wifi.exclamationmark")
                .foregroundColor(.orange)
            Text("Can't reach live updates — showing data from \(Text(lastUpdated, style: .relative)) ago. Retrying…")
                .font(.subheadline)
                .foregroundColor(.white.opacity(0.8))
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(0.12))
        .cornerRadius(8)
    }
}

// MARK: - Scheduled Train Info Banner
struct ScheduledTrainInfoBanner: View {
    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(systemName: "info.circle")
                .foregroundColor(.white.opacity(0.6))
            Text("This train is on the published schedule but hasn't appeared in the live feed yet. The train number will be confirmed once it becomes active.")
                .font(.subheadline)
                .foregroundColor(.white.opacity(0.8))
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.white.opacity(0.08))
        .cornerRadius(8)
    }
}

// MARK: - Journey Stop List
/// A train's stops trimmed to the rider's journey, with tappable "previous" /
/// "later" toggles that reveal the trimmed ends (issue #1840).
struct JourneyStopList<Row: View>: View {
    let stops: [StopV2]
    /// Boarding...alighting indices into `stops`; nil shows every stop.
    let journeyRange: ClosedRange<Int>?
    @ViewBuilder let row: (StopV2) -> Row

    @State private var showPrevious = false
    @State private var showLater = false

    /// Ignores a range that no longer fits `stops` (e.g. mid-refresh).
    private var range: ClosedRange<Int> {
        if let journeyRange, journeyRange.upperBound < stops.count { return journeyRange }
        return 0...(stops.count - 1)
    }

    var body: some View {
        if !stops.isEmpty {
            if range.lowerBound > 0 {
                toggle(showPrevious ? "Hide previous stops" : "Train has previous stops", isOn: $showPrevious)
            }
            ForEach(stops[(showPrevious ? 0 : range.lowerBound)...(showLater ? stops.count - 1 : range.upperBound)]) { stop in
                row(stop)
            }
            if range.upperBound < stops.count - 1 {
                toggle(showLater ? "Hide later stops" : "Train has later stops", isOn: $showLater)
            }
        }
    }

    private func toggle(_ title: String, isOn: Binding<Bool>) -> some View {
        Button {
            withAnimation { isOn.wrappedValue.toggle() }
        } label: {
            HStack {
                Image(systemName: isOn.wrappedValue ? "chevron.up" : "ellipsis")
                    .font(.caption)
                    .accessibilityHidden(true)
                Text(title)
                    .font(.caption)
                    .italic()
            }
            .foregroundColor(Color(white: 0.55))
            .padding(.horizontal, 20)
            // Whole row is the 44pt tap target, not just the caption glyphs (issue #1846).
            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityValue(isOn.wrappedValue ? "Expanded" : "Collapsed")
    }
}

// MARK: - Stop Row V2
struct StopRowV2: View {
    let stop: StopV2
    /// Name to show for this stop, resolved to match what the user picked at
    /// their boarding/alighting station (issue #1418). Defaults to nil so other
    /// call sites (e.g. TripDetailsView) keep the stop's own name.
    var stationDisplayName: String? = nil
    let isDestination: Bool
    let isDeparture: Bool
    let isBoarding: Bool
    let boardingTrack: String?
    let train: TrainV2
    let departureStationCode: String?
    let shouldShowJourneyPredictions: Bool

    @State private var showPulse = false
    @State private var showPredictionExplanation = false
    
    // Helper to check if this stop is cancelled
    private var isCancelled: Bool {
        return stop.rawStatus?.amtrakStatus == "CANCELLED"
    }

    /// Subway bullets for every line serving this stop's station complex.
    /// Empty for non-subway trains.
    private var stationLineBullets: [String] {
        guard train.dataSource == "SUBWAY" else { return [] }
        return SubwayLines.lines(forStationCode: stop.stationCode)
    }
    
    // Helper to determine if this is the origin station (first stop)
    private var isOriginStation: Bool {
        return isDeparture
    }
    
    // Helper to determine if this is final destination (last stop)
    private var isFinalDestination: Bool {
        return isDestination
    }

    // Determine if this is the next important station
    private var isNextImportantStation: Bool {
        // If train hasn't departed from origin yet, highlight the origin
        let hasDeparted = departureStationCode.map { train.hasTrainDepartedFromStation($0) } ?? false
        if !hasDeparted {
            return isDeparture
        }
        
        // Fallback: Find first non-departed stop
        if let stops = train.stops {
            let firstUpcomingStop = stops.first { !$0.hasDepartedStation }
            if let upcoming = firstUpcomingStop {
                return stop.stationCode == upcoming.stationCode
            }
        }
        
        // If journey seems complete (all stops departed), highlight destination
        let allDeparted = train.stops?.allSatisfy { $0.hasDepartedStation } ?? false
        if allDeparted && isDestination {
            return true
        }
        
        return false
    }
    
    private var enhancedTimeDisplay: (arrival: String?, departure: String?, details: [String]) {
        // For cancelled stops: Don't show any times
        if isCancelled {
            return (nil, nil, [])
        }
        
        let formatter = DateFormatter.easternTimeShort

        // For departed stops: Show only "Departed X:XX PM" with delay indicator.
        // bestKnownDeparture falls back to the live estimate before the
        // timetable, so a stop the train passed late still reports its delay
        // instead of echoing the schedule back as an on-time departure
        // (issue #1768). When it does fall through to the schedule the delay
        // computes to zero and no badge is shown, as before.
        // train.bestKnownDeparture(at:) rather than stop.bestKnownDeparture:
        // this branch runs before the isFinalDestination one, so a departed
        // NJT terminal lands here, and StopV2 alone would hand back the later
        // turnaround DEP_TIME — rendering "Departed: <turnaround>" with a
        // fabricated "+Nm delay" on a train that arrived on time (issue #1799,
        // the #1492 turnaround on a different row).
        if stop.hasDepartedStation {
            if let departedTime = train.bestKnownDeparture(at: stop) {
                let delayText = departureDelayText(actual: departedTime, scheduled: stop.scheduledDeparture)
                let departureText = "Departed: \(formatter.string(from: departedTime))" + (delayText.isEmpty ? "" : " (\(delayText))")
                return (nil, departureText, [])
            } else {
                return (nil, "Departed: --:--", [])
            }
        }
        
        // For origin station: Show only departure time
        if isOriginStation {
            if let correctedDepartureTime = stop.actualDeparture {
                let delayText = departureDelayText(actual: correctedDepartureTime, scheduled: stop.scheduledDeparture)
                let departureText = "Departure: \(formatter.string(from: correctedDepartureTime))" + (delayText.isEmpty ? "" : " (\(delayText))")
                return (nil, departureText, [])
            // The user's boarding stop can be an intermediate stop of the train's
            // journey, where NJT stores the schedule in updated_departure and the
            // live estimate in updated_arrival. Use liveEstimatedDeparture so the
            // shown departure reflects the delay (see StopV2.liveEstimatedDeparture).
            } else if let estimatedDeparture = stop.liveEstimatedDeparture {
                let departureText = "Departure: \(formatter.string(from: estimatedDeparture))"
                return (nil, departureText, [])
            } else if let scheduledDeparture = stop.scheduledDeparture {
                return (nil, "Departure: \(formatter.string(from: scheduledDeparture))", [])
            } else {
                return (nil, "Departure: --:--", [])
            }
        }
        
        // For destination station: Show only arrival time
        if isFinalDestination {
            if let actualArrival = stop.actualArrival {
                let delayText = arrivalDelayText(actual: actualArrival, scheduled: stop.scheduledArrival)
                let arrivalText = "Arrival: \(formatter.string(from: actualArrival))" + (delayText.isEmpty ? "" : " (\(delayText))")
                return (arrivalText, nil, [])
            } else if let estimatedArrival = stop.updatedArrival {
                let delayText = arrivalDelayText(actual: estimatedArrival, scheduled: stop.scheduledArrival)
                let arrivalText = "Arrival: \(formatter.string(from: estimatedArrival))" + (delayText.isEmpty ? "" : " (\(delayText))")
                return (arrivalText, nil, [])
            } else if let scheduledArrival = stop.scheduledArrival {
                return ("Arrival: \(formatter.string(from: scheduledArrival))", nil, [])
            } else {
                return ("Arrival: --:--", nil, [])
            }
        }

        // For upcoming stops: Show only arrival time
        if let actualArrival = stop.actualArrival {
            let delayText = arrivalDelayText(actual: actualArrival, scheduled: stop.scheduledArrival)
            let arrivalText = "Arrival: \(formatter.string(from: actualArrival))" + (delayText.isEmpty ? "" : " (\(delayText))")
            return (arrivalText, nil, [])
        } else if let estimatedArrival = stop.updatedArrival {
            let delayText = arrivalDelayText(actual: estimatedArrival, scheduled: stop.scheduledArrival)
            let arrivalText = "Arrival: \(formatter.string(from: estimatedArrival))" + (delayText.isEmpty ? "" : " (\(delayText))")
            return (arrivalText, nil, [])
        } else if let scheduledArrival = stop.scheduledArrival {
            return ("Arrival: \(formatter.string(from: scheduledArrival))", nil, [])
        } else {
            return ("Arrival: --:--", nil, [])
        }
    }
    
    private func arrivalDelayText(actual: Date?, scheduled: Date?) -> String {
        StopV2.arrivalDelayBadge(arrival: actual, scheduledArrival: scheduled)
    }
    
    private func departureDelayText(actual: Date, scheduled: Date?) -> String {
        guard let scheduled = scheduled else { return "" }
        let delayMinutes = Int(actual.timeIntervalSince(scheduled) / 60)
        if delayMinutes > 1 {
            return "+\(delayMinutes)m delay"
        } else if delayMinutes < -2 {
            return "\(abs(delayMinutes))m early"
        }
        return "" // Don't show anything for on-time or 1 minute early
    }
    
    private var stopTimes: (arrival: String?, departure: String?) {
        let display = enhancedTimeDisplay
        return (display.arrival, display.departure)
    }

    private var hasTimingText: Bool {
        let times = stopTimes
        return times.arrival != nil || times.departure != nil
    }

    @ViewBuilder
    private var stationHeader: some View {
        HStack(spacing: 6) {
            Text(stationDisplayName ?? Stations.displayName(for: stop.stationName))
                .font(.subheadline)
                .foregroundColor(textColor)

            if isCancelled {
                Text("🚫")
                    .font(.subheadline)
            }
        }
    }

    @ViewBuilder
    private var timingText: some View {
        let times = stopTimes

        VStack(alignment: .leading, spacing: 2) {
            if let arrivalText = times.arrival {
                Text(arrivalText)
                    .font(.caption)
                    .fontWeight(.medium)
                    .foregroundColor(timeColor)
            }

            if let departureText = times.departure {
                Text(departureText)
                    .font(.caption)
                    .fontWeight(.medium)
                    .foregroundColor(timeColor)
            }
        }
    }

    @ViewBuilder
    private var stationAndTiming: some View {
        VStack(alignment: .leading, spacing: 4) {
            stationHeader

            if hasTimingText {
                timingText
            }
        }
    }

    @ViewBuilder
    private var layoutTimingText: some View {
        if hasTimingText {
            timingText
        } else {
            Color.clear.frame(width: 0, height: 0)
        }
    }

    @ViewBuilder
    private var stationContent: some View {
        if stationLineBullets.isEmpty {
            stationAndTiming
        } else {
            StopTextBadgesLayout(spacing: 6) {
                stationHeader
                layoutTimingText

                SubwayLineChips(
                    lines: stationLineBullets,
                    size: 14,
                    rowAlignment: .trailing,
                    rowDistribution: .balanced
                )
            }
        }
    }

    var body: some View {
        HStack(spacing: 12) {
            // Stop indicator
            Circle()
                .fill(stopColor)
                .frame(width: 12, height: 12)
            
            stationContent
                .frame(maxWidth: .infinity, alignment: .leading)
            
            // Show prediction if available and samples > 0
            if let predictedArrival = stop.predictedArrival,
               let bestKnown = stop.bestKnownArrival,
               let samples = stop.predictedArrivalSamples,
               samples > 0,
               !stop.hasDepartedStation,
               predictedArrival.timeIntervalSince(bestKnown) > 240,
               shouldShowJourneyPredictions {
                HStack(spacing: 4) {
                    Text("🐀✨")
                        .font(.callout)
                    Text(DateFormatter.easternTimeShort.string(from: predictedArrival))
                        .font(.caption)
                        .fontWeight(.medium)
                        .foregroundColor(predictionDelayColor(predicted: predictedArrival, scheduled: stop.bestKnownArrival))
                }
                .frame(maxHeight: .infinity, alignment: .center)
                .onTapGesture {
                    showPredictionExplanation = true
                }
            } 
        }
        .padding(.vertical, 4)
        .padding(.horizontal, 8)
        .background(backgroundColor)
        .cornerRadius(TrackRatTheme.CornerRadius.sm)
        .sheet(isPresented: $showPredictionExplanation) {
            PredictionExplanationSheet()
        }
    }
    
    private var stopColor: Color {
        if isCancelled { return Color(white: 0.55) }
        if isNextImportantStation { return Color(red: 1.0, green: 0.584, blue: 0.0) }
        if stop.hasDepartedStation { return Color(white: 0.55) }
        return .black.opacity(0.6)
    }
    
    private var textColor: Color {
        if isCancelled { return Color(white: 0.55) }
        if stop.hasDepartedStation { return Color(white: 0.55) }
        return .black
    }
    
    private func predictionDelayColor(predicted: Date, scheduled: Date?) -> Color {
        guard let scheduled = scheduled else {
            return .black  // Default to black if no scheduled time
        }
        
        let delaySeconds = predicted.timeIntervalSince(scheduled)
        let delayMinutes = delaySeconds / 60.0
        
        if delayMinutes >= 5 && delayMinutes <= 9 {
            return .black          // 5-9 minutes: black text
        } else if delayMinutes >= 10 && delayMinutes <= 19 {
            return Color(red: 0.8, green: 0.4, blue: 0)  // 10-19 minutes: slightly dark orange
        } else if delayMinutes >= 20 {
            return Color(red: 0.7, green: 0, blue: 0)    // ≥20 minutes: dark red
        } else {
            return .black          // Default to black for other cases (< 5 minutes)
        }
    }
    
    private var timeColor: Color {
        if isCancelled { return Color(white: 0.55) }
        if stop.hasDepartedStation { return Color(white: 0.55) }
        return .black.opacity(0.6)
    }
    
    private var backgroundColor: Color {
        if isCancelled { return .clear }
        if isNextImportantStation { return Color(red: 1.0, green: 0.584, blue: 0.0).opacity(0.1) }
        return .clear
    }
}

private struct StopTextBadgesLayout: Layout {
    var spacing: CGFloat
    var textSpacing: CGFloat = 4
    var maxBadgeWidthRatio: CGFloat = 0.5

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard subviews.count == 3 else { return .zero }

        let proposedWidth = resolvedWidth(proposal.width, fallback: idealWidth(for: subviews))
        let sizes = measuredSizes(for: subviews, width: proposedWidth)

        return CGSize(
            width: proposedWidth,
            height: max(sizes.textHeight, sizes.badges.height)
        )
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        guard subviews.count == 3 else { return }

        let width = resolvedWidth(bounds.width, fallback: idealWidth(for: subviews))
        let sizes = measuredSizes(for: subviews, width: width)
        let centeredBadgeY = bounds.minY + (sizes.header.height - sizes.badges.height) / 2
        let badgesY = sizes.badges.height <= sizes.header.height ? centeredBadgeY : bounds.minY

        subviews[0].place(
            at: CGPoint(x: bounds.minX, y: bounds.minY),
            proposal: ProposedViewSize(width: sizes.textWidth, height: sizes.header.height)
        )

        subviews[1].place(
            at: CGPoint(x: bounds.minX, y: bounds.minY + sizes.header.height + sizes.textSpacing),
            proposal: ProposedViewSize(width: sizes.textWidth, height: sizes.timing.height)
        )

        subviews[2].place(
            at: CGPoint(x: bounds.maxX - sizes.badges.width, y: badgesY),
            proposal: ProposedViewSize(width: sizes.badges.width, height: sizes.badges.height)
        )
    }

    private func measuredSizes(
        for subviews: Subviews,
        width: CGFloat
    ) -> (header: CGSize, timing: CGSize, badges: CGSize, textWidth: CGFloat, textHeight: CGFloat, textSpacing: CGFloat) {
        let unconstrainedBadges = subviews[2].sizeThatFits(.unspecified)
        let hasBadges = unconstrainedBadges.width > 0 && unconstrainedBadges.height > 0
        let activeSpacing = hasBadges ? spacing : 0
        let contentWidth = max(0, width - activeSpacing)
        let badgeMaxWidth = hasBadges ? contentWidth * maxBadgeWidthRatio : 0
        let badges = hasBadges
            ? subviews[2].sizeThatFits(ProposedViewSize(width: badgeMaxWidth, height: nil))
            : .zero
        let badgeWidth = min(badges.width, badgeMaxWidth)
        let textWidth = hasBadges ? max(0, contentWidth - badgeWidth) : width
        let header = subviews[0].sizeThatFits(ProposedViewSize(width: textWidth, height: nil))
        let timing = subviews[1].sizeThatFits(ProposedViewSize(width: textWidth, height: nil))
        let activeTextSpacing = timing.width > 0 && timing.height > 0 ? textSpacing : 0
        let textHeight = header.height + activeTextSpacing + timing.height

        return (
            CGSize(width: textWidth, height: header.height),
            CGSize(width: textWidth, height: timing.height),
            CGSize(width: badgeWidth, height: badges.height),
            textWidth,
            textHeight,
            activeTextSpacing
        )
    }

    private func resolvedWidth(_ width: CGFloat?, fallback: CGFloat) -> CGFloat {
        guard let width, width.isFinite else {
            return fallback.isFinite ? max(0, fallback) : 0
        }
        return max(0, width)
    }

    private func idealWidth(for subviews: Subviews) -> CGFloat {
        let header = subviews[0].sizeThatFits(.unspecified)
        let timing = subviews[1].sizeThatFits(.unspecified)
        let badges = subviews[2].sizeThatFits(.unspecified)
        let activeSpacing = badges.width > 0 && badges.height > 0 ? spacing : 0
        return max(header.width, timing.width) + activeSpacing + badges.width
    }
}

// MARK: - View Model
@MainActor
class TrainDetailsViewModel: ObservableObject {
    @Published var train: TrainV2?
    @Published var isLoading = false
    @Published var isLoadingStops = false  // True when we have partial train data awaiting stops
    @Published var error: String?
    @Published var triggerTrackAssignedHaptic = false

    /// Non-nil when the displayed train data is older than the cache freshness
    /// window and couldn't be refreshed (e.g. no cell service after tapping a
    /// Live Activity). Drives the stale-data banner; cleared by the next
    /// successful fetch.
    @Published var staleDataTimestamp: Date?

    /// When the currently displayed train data was last fetched (network) or
    /// cached. Decides whether a failed refresh leaves us showing stale data.
    private var trainDataAsOf: Date?

    /// How many successful fetches have landed for this screen. The track
    /// prediction card keys its fetch branch on this so a distribution it had
    /// to request separately is refreshed with the poll rather than pinned to
    /// whatever the first request returned (#1751).
    @Published private(set) var refreshGeneration = 0

    // Prefetched secondary data (loaded in parallel with main train fetch)
    @Published var prefetchedSummary: OperationsSummaryResponse?
    @Published var prefetchedDelayForecast: DelayForecastResponse?
    @Published var prefetchedTrackPrediction: PredictionData?

    // Flexible initialization parameters
    private let databaseId: Int?
    let trainNumber: String?  // Made public for transaction tracking
    private let preferredStationCode: String?
    private let journeyDate: Date?
    private let dataSource: String?  // Data source for disambiguation (NJT, AMTRAK, PATH, PATCO)

    // Store current origin and destination for stop filtering
    private var currentOriginStationCode: String?
    private var currentDestinationStationCode: String?
    private var currentDestinationName: String?  // Keep for display purposes

    private let apiService = APIService.shared
    private let cacheService = TrainCacheService.shared

    // Legacy initializer for backwards compatibility
    init(trainId: Int) {
        self.databaseId = trainId
        self.trainNumber = nil
        self.preferredStationCode = nil
        self.journeyDate = nil
        self.dataSource = nil
    }

    // New flexible initializer
    init(databaseId: Int? = nil, trainNumber: String? = nil, fromStationCode: String? = nil, journeyDate: Date? = nil, dataSource: String? = nil) {
        self.databaseId = databaseId
        self.trainNumber = trainNumber
        self.preferredStationCode = fromStationCode
        self.journeyDate = journeyDate
        self.dataSource = dataSource
    }
    
    // Computed property for backwards compatibility
    var trainId: Int {
        return databaseId ?? 0
    }

    /// Adaptive polling interval based on time-to-departure.
    /// Polls faster when track assignment is most likely (close to departure).
    var pollingInterval: Double {
        guard let departureTime = train?.departure.updatedTime ?? train?.departure.scheduledTime else {
            return 30
        }
        let minutesToDeparture = departureTime.timeIntervalSinceNow / 60
        if minutesToDeparture <= 0 {
            // Already departed — track info is static
            return 30
        } else if minutesToDeparture <= 5 {
            // Active boarding window
            return 10
        } else if minutesToDeparture <= 15 {
            // Track assignment likely imminent
            return 15
        } else {
            return 30
        }
    }

    // Display properties
    @Published var displayableTrainStops: [StopV2] = []
    /// Origin...destination indices into `train.stops`; nil when unknown, so every stop shows.
    @Published var journeyStopRange: ClosedRange<Int>?

    private func updateDisplayableTrainStops() {
        guard let stops = train?.stops,
              let originStationCode = currentOriginStationCode,
              let destinationStationCode = currentDestinationStationCode else {
            journeyStopRange = nil
            displayableTrainStops = train?.stops ?? []
            return
        }

        journeyStopRange = stops.journeyRange(from: originStationCode, to: destinationStationCode)
        displayableTrainStops = journeyStopRange.map { Array(stops[$0]) } ?? stops
    }

    @Published var journeyProgressPercentage: Int = 0
    @Published var journeyStopsCompleted: Int = 0
    @Published var journeyTotalStops: Int = 0

    private func updateComputedProperties() {
        updateDisplayableTrainStops()
        updateJourneyProgress()
    }
    
    private func updateJourneyProgress() {
        guard let stops = train?.stops else {
            journeyProgressPercentage = 0
            journeyStopsCompleted = 0
            journeyTotalStops = 0
            return
        }
        
        let completedStops = stops.filter { $0.hasDepartedStation }.count
        let totalStops = stops.count
        
        journeyStopsCompleted = completedStops
        journeyTotalStops = totalStops
        journeyProgressPercentage = totalStops > 0 ? (completedStops * 100) / totalStops : 0
    }
    
    func loadTrainDetails(fromStationCode: String? = nil, toStationCode: String? = nil, selectedDestinationName: String? = nil, existingTrain: TrainV2? = nil) async {
        error = nil

        // Store current origin and destination for filtering
        self.currentOriginStationCode = fromStationCode
        self.currentDestinationStationCode = toStationCode
        self.currentDestinationName = selectedDestinationName

        // Get the train identifier for cache operations
        let trainIdentifier = trainNumber ?? databaseId.map(String.init) ?? ""
        let effectiveDate = journeyDate ?? Date()

        // Auxiliary data (operations summary, delay forecast, track prediction) is fetched
        // in parallel for every load path — cache hit, existingTrain, and cold network.
        // Without this, child views observing prefetchedSummary/Forecast/TrackPrediction
        // would see nil whenever the main train comes from the cache, since the cached
        // path skipped this fetch.
        Task {
            await self.prefetchSecondaryData(
                trainId: trainNumber ?? "",
                fromStation: fromStationCode,
                toStation: toStationCode,
                journeyDate: journeyDate
            )
        }

        // PRIORITY 1: Render any cached data instantly, reconcile in background.
        // Stale entries (past the 5-minute freshness window) are rendered too,
        // because last-known stops beat an endless spinner when the network is
        // gone. Critical for Live Activity taps: the Activity's ContentState has
        // progress info but no stops array, so the cache (written by
        // LiveActivityService.fetchAndUpdateTrain) is the only instant source of
        // departed-stops state. The pushed ContentState is then overlaid on top:
        // APNs keeps updating the activity while the app is suspended, so it is
        // often newer than the cache.
        if !trainIdentifier.isEmpty,
           let cached = cacheService.getCachedTrain(
               trainNumber: trainIdentifier,
               date: effectiveDate,
               dataSource: dataSource,
               allowStale: true
           ) {
            print("📦 Loading from cache (\(cached.ageSeconds)s old\(cached.isExpired ? ", stale" : "")) - instant display")
            var cachedTrain = cached.train
            var dataAsOf = cached.cachedAt
            if let pushedState = LiveActivityService.shared.pushedContentState(
                forTrainId: trainIdentifier,
                dataSource: dataSource ?? cachedTrain.dataSource
            ) {
                cachedTrain = cachedTrain.applyingLiveActivityState(pushedState, ifNewerThan: dataAsOf)
                dataAsOf = max(dataAsOf, Date(timeIntervalSince1970: pushedState.dataTimestamp))
            }
            train = cachedTrain
            trainDataAsOf = dataAsOf
            // Even when the render is stale, don't arm the stale banner yet —
            // its "Can't reach live updates" copy would be a lie for the ~1s an
            // online user waits for the refresh below to succeed. If we really
            // are offline, that refresh fails fast and markRefreshFailed arms
            // the banner with this same trainDataAsOf.
            staleDataTimestamp = nil
            updateComputedProperties()
            await refreshTrainDetailsInBackground(fromStationCode: fromStationCode, toStationCode: toStationCode, selectedDestinationName: selectedDestinationName)
            return
        }

        // PRIORITY 2: Use existingTrain from appState for instant header display (first visit)
        if let existingTrain = existingTrain {
            let hasStops = existingTrain.stops != nil && !existingTrain.stops!.isEmpty
            print("⚡ Using existing train from appState - instant display (hasStops: \(hasStops))")
            train = existingTrain
            // appState.currentTrain was fetched during this session's recent
            // navigation; approximating its age as "now" lets markRefreshFailed
            // arm the stale banner if refreshes keep failing from here on.
            trainDataAsOf = Date()
            updateComputedProperties()

            // If train doesn't have stops, show loading indicator for stops section
            if !hasStops {
                isLoadingStops = true
            }

            // Only cache if train has stops data (don't overwrite good cache with partial data)
            if !trainIdentifier.isEmpty && hasStops {
                cacheService.cacheTrain(
                    existingTrain,
                    trainNumber: trainIdentifier,
                    date: effectiveDate,
                    dataSource: dataSource ?? existingTrain.dataSource
                )
            }

            // Background refresh to get full data (including stops if missing)
            await refreshTrainDetailsInBackground(fromStationCode: fromStationCode, toStationCode: toStationCode, selectedDestinationName: selectedDestinationName)
            return
        }

        // PRIORITY 3: No cached data and no existing train - show loading indicator and fetch from network
        print("🌐 No cache available - fetching from network")
        isLoading = true

        do {
            // Use the flexible API method with dataSource for disambiguation
            let fetchedTrain = try await apiService.fetchTrainDetailsFlexible(
                id: databaseId.map(String.init),
                trainId: trainNumber,
                fromStationCode: fromStationCode ?? preferredStationCode,
                date: journeyDate,
                dataSource: dataSource
            )

            train = fetchedTrain
            markDataFetched()

            // Cache the newly fetched train
            if !trainIdentifier.isEmpty {
                cacheService.cacheTrain(
                    fetchedTrain,
                    trainNumber: trainIdentifier,
                    date: effectiveDate,
                    dataSource: dataSource ?? fetchedTrain.dataSource
                )
            }

            // Update all computed properties after setting train
            updateComputedProperties()

        } catch {
            // Handle APIError.noData specifically
            if let apiError = error as? APIError {
                switch apiError {
                case .noData:
                    self.error = "Train not found"
                default:
                    self.error = apiError.localizedDescription
                }
            } else {
                self.error = error.localizedDescription
            }
        }

        isLoading = false
    }

    /// Fetches fresh data in background without showing loading indicator
    private func refreshTrainDetailsInBackground(fromStationCode: String? = nil, toStationCode: String? = nil, selectedDestinationName: String? = nil) async {
        let trainIdentifier = trainNumber ?? databaseId.map(String.init) ?? "unknown"
        let effectiveDate = journeyDate ?? Date()

        defer {
            // Always clear stops loading state when background refresh completes
            isLoadingStops = false
        }

        do {
            print("🔄 Background refresh for train \(trainIdentifier)")

            let newTrain = try await apiService.fetchTrainDetailsFlexible(
                id: databaseId.map(String.init),
                trainId: trainNumber,
                fromStationCode: fromStationCode ?? preferredStationCode,
                date: journeyDate,
                dataSource: dataSource
            )

            // Cache the fresh data
            if trainIdentifier != "unknown" {
                cacheService.cacheTrain(
                    newTrain,
                    trainNumber: trainIdentifier,
                    date: effectiveDate,
                    dataSource: dataSource ?? newTrain.dataSource
                )
            }

            print("✅ Background refresh successful - updating UI")

            // Check for track assignment (fire haptic on prediction→actual transition)
            if let currentTrain = train,
               currentTrain.track == nil && newTrain.track != nil {
                triggerTrackAssignedHaptic = true
            }

            // Update UI with fresh data (seamless update)
            train = newTrain
            markDataFetched()
            updateComputedProperties()

        } catch {
            // Silent failure for background refresh - user already has cached data
            print("⚠️ Background refresh failed (not critical): \(error)")
            markRefreshFailed()
        }
    }

    /// Records a successful network fetch: data is fresh, clear any stale banner.
    private func markDataFetched() {
        trainDataAsOf = Date()
        staleDataTimestamp = nil
        refreshGeneration += 1
    }

    /// Records a failed refresh: once the data on screen has aged past the cache
    /// freshness window, surface the stale banner. Polling keeps retrying, and
    /// the next successful fetch clears it via markDataFetched.
    private func markRefreshFailed() {
        guard train != nil, let dataAsOf = trainDataAsOf, isStale(dataAsOf) else { return }
        staleDataTimestamp = dataAsOf
    }

    /// Whether data fetched at the given time is past the cache freshness window.
    private func isStale(_ dataAsOf: Date) -> Bool {
        Date().timeIntervalSince(dataAsOf) > TrainCacheService.CachedTrain.freshnessWindow
    }
    
    func refreshTrainDetails(fromStationCode: String? = nil, toStationCode: String? = nil, selectedDestinationName: String? = nil) async {
        // Store current origin and destination for filtering
        self.currentOriginStationCode = fromStationCode
        self.currentDestinationStationCode = toStationCode
        self.currentDestinationName = selectedDestinationName

        let trainIdentifier = trainNumber ?? databaseId.map(String.init) ?? "unknown"
        let effectiveDate = journeyDate ?? Date()

        // Silent refresh
        do {
            print("🔄 TrainDetailsView refreshing train \(trainIdentifier) from \(fromStationCode ?? preferredStationCode ?? "none")")

            let newTrain = try await apiService.fetchTrainDetailsFlexible(
                id: databaseId.map(String.init),
                trainId: trainNumber,
                fromStationCode: fromStationCode ?? preferredStationCode,
                date: journeyDate,
                dataSource: dataSource
            )

            print("✅ TrainDetailsView refresh successful for train \(trainIdentifier)")

            // Cache the fresh data
            if trainIdentifier != "unknown" {
                cacheService.cacheTrain(
                    newTrain,
                    trainNumber: trainIdentifier,
                    date: effectiveDate,
                    dataSource: dataSource ?? newTrain.dataSource
                )
            }

            // Check if Live Activity should auto-end (Primary Fix)
            let liveService = LiveActivityService.shared
            if liveService.isActivityActive,
               let currentActivity = liveService.currentActivity,
               currentActivity.attributes.matchesTrain(
                   trainId: newTrain.trainId,
                   dataSource: newTrain.dataSource
               ) {

                print("🔍 Checking Live Activity auto-end for train \(newTrain.trainId)")

                if liveService.shouldEndActivity(train: newTrain, activity: currentActivity) {
                    print("🏁 Auto-ending Live Activity from TrainDetailsView refresh")

                    Task {
                        await liveService.endCurrentActivity()
                    }
                } else {
                    print("✅ Live Activity continues - journey not complete")
                }
            }

            // Check for boarding status change
            if let currentTrain = train {
                // Check for track assignment
                if currentTrain.track == nil && newTrain.track != nil {
                    triggerTrackAssignedHaptic = true
                }
            }

            // Ensure UI updates properly on main queue
            DispatchQueue.main.async { [weak self] in
                self?.objectWillChange.send()
                self?.train = newTrain
                self?.markDataFetched()
                self?.updateComputedProperties()
            }
        } catch {
            print("❌ TrainDetailsView refresh failed for train \(trainId): \(error)")
            print("❌ Full error details: \(String(describing: error))")
            markRefreshFailed()
        }
    }

    /// Prefetch secondary data (summary, delay forecast, track prediction) in parallel.
    /// Called concurrently with the main train fetch to eliminate the loading waterfall.
    private func prefetchSecondaryData(trainId: String, fromStation: String?, toStation: String?, journeyDate: Date?) async {
        guard !trainId.isEmpty else { return }

        async let summaryResult: OperationsSummaryResponse? = {
            try? await apiService.fetchOperationsSummary(
                scope: .train,
                fromStation: fromStation,
                toStation: toStation,
                trainId: trainId
            )
        }()

        async let forecastResult: DelayForecastResponse? = {
            guard let stationCode = fromStation, let date = journeyDate else { return nil }
            return try? await apiService.getDelayForecast(
                trainId: trainId,
                stationCode: stationCode,
                journeyDate: date
            )
        }()

        async let trackResult: PredictionData? = {
            guard let stationCode = fromStation,
                  StaticTrackDistributionService.supportedStations.contains(stationCode),
                  let date = journeyDate else { return nil }
            do {
                let prediction = try await apiService.getPlatformPrediction(
                    stationCode: stationCode,
                    trainId: trainId,
                    journeyDate: date
                )
                return PredictionData(trackProbabilities: prediction.convertToTrackProbabilities())
            } catch {
                return nil
            }
        }()

        prefetchedSummary = await summaryResult
        prefetchedDelayForecast = await forecastResult
        prefetchedTrackPrediction = await trackResult
    }
}

// MARK: - Train Progress Indicator
struct TrainProgressIndicator: View {
    let progress: Double
    @State private var trainOffset: CGFloat = 0
    @State private var showPulse = false
    
    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                // Track
                RoundedRectangle(cornerRadius: TrackRatTheme.CornerRadius.xs)
                    .fill(Color.gray.opacity(0.3))
                    .frame(height: 8)

                // Progress track
                RoundedRectangle(cornerRadius: TrackRatTheme.CornerRadius.xs)
                    .fill(LinearGradient(
                        colors: [Color.green, Color.blue],
                        startPoint: .leading,
                        endPoint: .trailing
                    ))
                    .frame(width: geometry.size.width * progress, height: 8)
                
                // Train icon
                Image(systemName: "tram.fill")
                    .font(.title2)
                    .foregroundColor(.orange)
                    .shadow(color: .black.opacity(0.3), radius: 2, x: 0, y: 1)
                    .scaleEffect(showPulse ? 1.1 : 1.0)
                    .offset(x: trainOffset)
                    .onAppear {
                        // Calculate initial position
                        trainOffset = max(0, min(geometry.size.width - 30, geometry.size.width * progress - 15))
                        
                        // Start pulsing animation
                        withAnimation(.easeInOut(duration: 1).repeatForever(autoreverses: true)) {
                            showPulse = true
                        }
                    }
                    .onChange(of: progress) { oldValue, newProgress in
                        // Animate train movement
                        withAnimation(.easeInOut(duration: 0.5)) {
                            trainOffset = max(0, min(geometry.size.width - 30, geometry.size.width * newProgress - 15))
                        }
                    }
            }
        }
        .frame(height: 30)
    }
}

// Note: Consolidated data functionality is now built into TrainV2 model

// Note: Position tracking is now available through TrainV2.trainPosition


// MARK: - Segmented Track Prediction View

/// Where `SegmentedTrackPredictionView` sources the distribution it displays.
enum TrackPredictionSource: Equatable {
    /// The distribution carried inline on the train details response, which
    /// refreshes on every poll.
    case inline
    /// The one-time prefetch from the initial screen load. First paint only.
    case prefetched
    /// Ask `StaticTrackDistributionService` for a current distribution.
    case fetch
}

struct SegmentedTrackPredictionView: View {
    let train: TrainV2
    let isDepartingFromNYPenn: Bool
    let prefetchedPredictions: PredictionData?
    /// Increments once per successful train-details fetch. Only the fetch
    /// branch reads it, as the one thing about that branch that changes from
    /// poll to poll — see `predictionTaskID`.
    let refreshGeneration: Int
    @Environment(\.accessibilityReduceMotion) private var accessibilityReduceMotion
    @State private var adjustedPredictions: PredictionData?
    @State private var isLoadingPredictions = true
    /// Whether any load has finished, successfully or not. Gates the spinner so
    /// a background refresh never re-shows it: `isLoadingPredictions` is part of
    /// the card's visibility condition, so raising it on every poll would flash
    /// an empty loading card at a rider who is looking at nothing.
    @State private var hasCompletedInitialLoad = false
    @State private var isExpanded = false
    @State private var showWaitingLink = false
    
    private var predictionSegments: [TrackPredictionSegment] {
        guard let trackProbabilities = adjustedPredictions?.trackProbabilities else {
            return []
        }
        return TrackPredictionSegment.makeSegments(
            from: trackProbabilities,
            groupTracksAtNYPenn: train.originStationCode == "NY"
        )
    }

    private var rankedPredictionSegments: [TrackPredictionSegment] {
        predictionSegments.sortedByProbability
    }

    private var predictionAccessibilityValue: String {
        Self.predictionAccessibilityValue(
            isLoading: isLoadingPredictions,
            isExpanded: isExpanded,
            segments: predictionSegments
        )
    }

    /// What VoiceOver reads for the card's tap target. The header and the bar
    /// are one button, so the bar's summary is announced here rather than as an
    /// element of its own.
    static func predictionAccessibilityValue(
        isLoading: Bool,
        isExpanded: Bool,
        segments: [TrackPredictionSegment]
    ) -> String {
        if isLoading { return "Loading" }
        let state = isExpanded ? "Expanded" : "Collapsed"
        guard !segments.isEmpty else { return state }
        let summary = segments.hasOnlyLowConfidencePredictions
            ? "No clear favorite"
            : segments.accessibilitySummary
        return "\(summary), \(state)"
    }

    private var predictionTaskID: String {
        Self.predictionTaskID(
            inlineProbabilities: train.trackPrediction?.platformProbabilities,
            prefetchedProbabilities: prefetchedPredictions?.trackProbabilities,
            trainId: train.trainId,
            track: train.track,
            refreshGeneration: refreshGeneration
        )
    }

    /// The identity of the current prediction task.
    ///
    /// Inline and prefetched distributions are fingerprinted, so the task
    /// re-runs exactly when the data it would show changes and not on every
    /// poll that repeats it.
    ///
    /// The fallback branch has no such content to key on: the view only exists
    /// while the track is unassigned, so `trainId` and `track` are both
    /// session-constant, and a distribution fetched from
    /// `StaticTrackDistributionService` would be loaded once and then frozen
    /// for as long as the screen stayed open — the staleness #1648 set out to
    /// remove, reappearing on the other branch. `refreshGeneration` ties that
    /// branch to the poll cycle instead, so each successful train-details fetch
    /// re-requests a current distribution.
    static func predictionTaskID(
        inlineProbabilities: [String: Double]?,
        prefetchedProbabilities: [String: Double]?,
        trainId: String,
        track: String?,
        refreshGeneration: Int
    ) -> String {
        if let inlineProbabilities {
            return "inline:\(TrackPredictionSegment.probabilityFingerprint(inlineProbabilities))"
        }
        if let prefetchedProbabilities {
            return "prefetched:\(TrackPredictionSegment.probabilityFingerprint(prefetchedProbabilities))"
        }
        return "fallback:\(trainId):\(track ?? "unassigned"):\(refreshGeneration)"
    }
    
    /// Which source satisfies the current prediction task.
    ///
    /// The prefetch is a first-paint shortcut and nothing more. It is fetched
    /// once, by `prefetchSecondaryData` on the initial load, and is never
    /// refreshed for the lifetime of the screen — `refreshTrainDetails`, the
    /// polling path, does not call it. So once anything has loaded, a poll whose
    /// response omits `trackPrediction` must re-request rather than reinstate a
    /// prefetch that is by then arbitrarily old: the task id changes when the
    /// inline distribution disappears, and without `hasLoadedPredictions` that
    /// re-run would pin the card to the initial-load snapshot indefinitely,
    /// since every later poll produces that same id and never re-runs the task.
    static func predictionSource(
        hasInlinePrediction: Bool,
        hasPrefetchedPrediction: Bool,
        isTrackAssigned: Bool,
        hasLoadedPredictions: Bool
    ) -> TrackPredictionSource {
        // An assigned track retires the card; `loadAdjustedPredictions` owns
        // that case, as it did before predictions became expandable.
        guard !isTrackAssigned else { return .fetch }
        if hasInlinePrediction { return .inline }
        if hasPrefetchedPrediction && !hasLoadedPredictions { return .prefetched }
        return .fetch
    }
    
    var body: some View {
        // The loader lives on this wrapper, outside the `if` below, and that
        // placement is the whole point. It used to be chained onto the VStack
        // *inside* the branch, so a fetch returning nil made both halves of the
        // condition false, removed the container, and took its own `.task` with
        // it — leaving nothing that could ever write `adjustedPredictions`
        // again. One transient miss (a 404, a dropped connection, or simply the
        // prefetch not having landed on a cold open) permanently killed the
        // card for the rest of the screen session. Mounted here the loader
        // survives an empty result, so the next poll carrying a distribution
        // brings the card back (#1751).
        //
        // The wrapper must be a real container, not a `Group`: SwiftUI applies
        // a modifier on a Group to each of its children, so the loader would
        // unmount with the card again. An empty VStack is zero-sized, so the
        // layout is unchanged whether the card renders or not.
        VStack(alignment: .leading, spacing: 0) {
            predictionCard
        }
        .task(id: predictionTaskID) {
            switch Self.predictionSource(
                hasInlinePrediction: train.trackPrediction != nil,
                hasPrefetchedPrediction: prefetchedPredictions != nil,
                isTrackAssigned: train.track != nil,
                hasLoadedPredictions: adjustedPredictions != nil
            ) {
            case .inline:
                adjustedPredictions = train.trackPrediction.map {
                    PredictionData(trackProbabilities: $0.platformProbabilities)
                }
                isLoadingPredictions = false
                hasCompletedInitialLoad = true
                revealWaitingLinkIfNeeded()
            case .prefetched:
                adjustedPredictions = prefetchedPredictions
                isLoadingPredictions = false
                hasCompletedInitialLoad = true
                revealWaitingLinkIfNeeded()
            case .fetch:
                await loadAdjustedPredictions()
            }
        }
    }

    @ViewBuilder
    private var predictionCard: some View {
        // Hide entire section when loading complete and no prediction data (404 from API)
        if isLoadingPredictions || adjustedPredictions != nil {
            VStack(alignment: .leading, spacing: 12) {
                // Header and summary are one tap target: riders tap the bar
                // they are looking at, not the chevron.
                Button(action: toggleExpansion) {
                    VStack(alignment: .leading, spacing: 12) {
                        HStack {
                            Image(systemName: "tram.circle.fill")
                                .foregroundColor(.black)
                                .font(.title2)

                            Text("Track Predictions")
                                .font(.headline)
                                .foregroundColor(.black)

                            Spacer()

                            if !predictionSegments.isEmpty {
                                Image(systemName: "chevron.down")
                                    .font(.caption)
                                    .fontWeight(.semibold)
                                    .foregroundColor(.black.opacity(0.55))
                                    .rotationEffect(.degrees(isExpanded ? 180 : 0))
                            }
                        }

                        if isLoadingPredictions {
                            ProgressView()
                                .frame(maxWidth: .infinity)
                                .frame(height: 64)
                        } else if predictionSegments.hasOnlyLowConfidencePredictions {
                            Text("No clear favorite")
                                .font(.subheadline)
                                .fontWeight(.medium)
                                .foregroundColor(Color(white: 0.6))
                                .frame(height: 64)
                                .frame(maxWidth: .infinity)
                        } else if !predictionSegments.isEmpty {
                            VStack(spacing: 8) {
                                // Labels for segments that need them above the bar
                                if hasSegmentsWithTopLabels {
                                    topLabelsView
                                }

                                // Main segmented bar
                                segmentedBarView
                                    .frame(height: 64)

                                // Percentages below the bar
                                bottomLabelsView
                            }
                            .padding(.top, 4)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(CardPressButtonStyle())
                .disabled(isLoadingPredictions || predictionSegments.isEmpty)
                .accessibilityLabel("Track predictions")
                .accessibilityValue(predictionAccessibilityValue)
                .accessibilityHint(
                    isExpanded
                        ? "Hides all predicted tracks and probabilities"
                        : "Shows all predicted tracks and probabilities"
                )

                // Kept outside the button so VoiceOver still reads each row and
                // the disclaimer; a tap anywhere on it collapses the card.
                if isExpanded && !rankedPredictionSegments.isEmpty {
                    expandedPredictionsView
                        .contentShape(Rectangle())
                        .onTapGesture(perform: toggleExpansion)
                        .transition(.opacity.combined(with: .move(edge: .top)))
                }

                // Penn Station waiting guide link for NY departures
                // Only Amtrak and NJ Transit have authored guide content; other systems
                // (e.g., LIRR) also depart from NY Penn but would be shown the wrong guide.
                if isDepartingFromNYPenn && showWaitingLink &&
                    (train.dataSource == "AMTRAK" || train.dataSource == "NJT") {
                    PennStationWaitingLink(isAmtrak: train.dataSource == "AMTRAK")
                        .transition(.opacity.combined(with: .move(edge: .top)))
                }
            }
            .padding()
            .background(Color.orange.opacity(0.05))
            .cornerRadius(TrackRatTheme.CornerRadius.md)
            .overlay(
                RoundedRectangle(cornerRadius: TrackRatTheme.CornerRadius.md)
                    .stroke(Color.orange.opacity(0.3), lineWidth: 1)
            )
        }
    }

    private func toggleExpansion() {
        guard !isLoadingPredictions, !predictionSegments.isEmpty else { return }

        if accessibilityReduceMotion {
            isExpanded.toggle()
        } else {
            withAnimation(.spring(response: 0.3, dampingFraction: 0.8)) {
                isExpanded.toggle()
            }
        }
        UIImpactFeedbackGenerator(style: .light).impactOccurred()
    }

    private var expandedPredictionsView: some View {
        VStack(alignment: .leading, spacing: 10) {
            Divider()
                .overlay(Color.black.opacity(0.15))
                .accessibilityHidden(true)

            Text("All predicted tracks")
                .font(.subheadline)
                .fontWeight(.semibold)
                .foregroundColor(.black)

            ForEach(rankedPredictionSegments) { segment in
                HStack(spacing: 12) {
                    Text(segment.trackLabel)
                        .font(.subheadline)
                        .foregroundColor(.black)

                    Spacer()

                    Text(segment.percentageText)
                        .font(.subheadline)
                        .fontWeight(.semibold)
                        .monospacedDigit()
                        .foregroundColor(.black)
                }
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(segment.trackLabel)
                .accessibilityValue(segment.percentageText)
            }

            Text("Based on historical or typical assignment patterns. Current track availability is considered when possible. Predictions can change.")
                .font(.caption)
                .foregroundColor(.black.opacity(0.65))
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func loadAdjustedPredictions() async {
        print("🔄 [TrainDetailsView] Loading predictions for train \(train.trainId)")
        print("   - Origin: \(train.originStationCode)")
        print("   - Is NY Penn: \(isDepartingFromNYPenn)")

        // Only the first load shows the spinner. Later refreshes run silently:
        // this flag is half the card's visibility condition, so raising it on a
        // poll would flash an empty loading card over whatever is on screen —
        // or, when the last result was empty, make the card blink into
        // existence every 30 seconds with nothing in it.
        isLoadingPredictions = !hasCompletedInitialLoad

        // Prefer inline prediction from train details response (refreshes every poll)
        let loadedPredictions: PredictionData?
        if let inline = train.trackPrediction {
            print("⚡ [TrainDetailsView] Using inline track prediction from train details")
            loadedPredictions = PredictionData(
                trackProbabilities: inline.platformProbabilities
            )
        } else {
            // Fallback to separate API call (older backend or track already assigned)
            loadedPredictions = await StaticTrackDistributionService.shared
                .getAdjustedPredictionData(for: train)
        }

        // A changed inline or prefetched distribution restarts this task. The
        // cancelled fallback must not overwrite that newer data when its API
        // call unwinds through the service's generic error handler.
        guard !Task.isCancelled else { return }
        adjustedPredictions = loadedPredictions
        isLoadingPredictions = false
        hasCompletedInitialLoad = true

        if let predictions = loadedPredictions {
            let trackCount = predictions.trackProbabilities?.count ?? 0
            print("✅ [TrainDetailsView] Got predictions with \(trackCount) tracks")
        } else {
            print("⚠️ [TrainDetailsView] No predictions returned")
        }

        // Show the waiting link with animation after predictions load
        revealWaitingLinkIfNeeded()
    }

    private func revealWaitingLinkIfNeeded() {
        if isDepartingFromNYPenn {
            if accessibilityReduceMotion {
                showWaitingLink = true
            } else {
                withAnimation(.easeInOut(duration: 0.3).delay(0.2)) {
                    showWaitingLink = true
                }
            }
        }
    }

    private var segmentedBarView: some View {
        GeometryReader { geometry in
            HStack(spacing: 0) {
                ForEach(predictionSegments) { segment in
                    segmentView(segment: segment, totalWidth: geometry.size.width)
                }
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: TrackRatTheme.CornerRadius.sm))
        .overlay(
            RoundedRectangle(cornerRadius: TrackRatTheme.CornerRadius.sm)
                .stroke(Color.black, lineWidth: 1)
        )
    }
    
    private func segmentView(segment: TrackPredictionSegment, totalWidth: CGFloat) -> some View {
        let segmentWidth = totalWidth * segment.probability

        return Rectangle()
            .fill(segment.color)
            .frame(width: segmentWidth)
            .overlay(
                segment.labelPosition == .inside ?
                Text(segment.displayText)
                    .font(segment.labelFont)
                    .fontWeight(.medium)
                    .foregroundColor(.black)
                    .lineLimit(3)
                    .multilineTextAlignment(.center)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.vertical, 8)
                    .opacity(1)
                : nil
            )
            .overlay(
                Rectangle()
                    .stroke(Color.black, lineWidth: 1)
            )
    }
    
    private var hasSegmentsWithTopLabels: Bool {
        predictionSegments.contains { $0.labelPosition == .above }
    }
    
    private var topLabelsView: some View {
        GeometryReader { geometry in
            HStack(spacing: 0) {
                ForEach(predictionSegments) { segment in
                    let segmentWidth = geometry.size.width * segment.probability
                    
                    VStack(spacing: 2) {
                        if segment.labelPosition == .above {
                            VStack(spacing: 1) {
                                Text(segment.topLabelText)
                                    .font(.caption2)
                                    .fontWeight(.medium)
                                    .foregroundColor(TrackRatTheme.Colors.onSurface)
                                
                                Rectangle()
                                    .fill(TrackRatTheme.Colors.surface.opacity(0.3))
                                    .frame(width: min(segmentWidth * 0.8, 20), height: 1)
                            }
                            .opacity(1)
                        }
                    }
                    .frame(width: segmentWidth)
                }
            }
        }
        .frame(height: 18)
    }
    
    private var bottomLabelsView: some View {
        GeometryReader { geometry in
            HStack(spacing: 0) {
                ForEach(predictionSegments) { segment in
                    let segmentWidth = geometry.size.width * segment.probability
                    
                    VStack {
                        if segment.probability >= 0.15 {
                            Text(segment.percentageText)
                                .font(.caption2)
                                .fontWeight(.medium)
                                .foregroundColor(.black)
                        }
                    }
                    .frame(width: segmentWidth)
                }
            }
        }
        .frame(height: 16)
    }
    
}

/// Dims a card-sized button while pressed. The prediction card has no button
/// chrome, so this is the only cue that the bar responds to a tap.
private struct CardPressButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .opacity(configuration.isPressed ? 0.6 : 1)
            .animation(.easeOut(duration: 0.15), value: configuration.isPressed)
    }
}

// MARK: - Track Prediction Segment Model
struct TrackPredictionSegment: Identifiable, Equatable {
    let id: String
    let platformName: String
    let probability: Double
    let rank: Int
    let isOthersGroup: Bool
    let detailText: String
    
    init(id: String, platformName: String, probability: Double, rank: Int, isOthersGroup: Bool = false, detailText: String = "") {
        self.id = id
        self.platformName = platformName
        self.probability = probability
        self.rank = rank
        self.isOthersGroup = isOthersGroup
        self.detailText = detailText
    }

    static func makeSegments(
        from trackProbabilities: [String: Double],
        groupTracksAtNYPenn: Bool
    ) -> [TrackPredictionSegment] {
        let displayedProbabilities = groupTracksAtNYPenn
            ? PredictionData.groupTracksByPlatform(trackProbabilities)
            : trackProbabilities
        let sortedPlatforms = displayedProbabilities.sorted { first, second in
            let firstNumber = platformNumber(from: first.key)
            let secondNumber = platformNumber(from: second.key)
            if firstNumber == secondNumber {
                return first.key.localizedStandardCompare(second.key) == .orderedAscending
            }
            return firstNumber < secondNumber
        }

        return sortedPlatforms.enumerated().map { index, platform in
            TrackPredictionSegment(
                id: platform.key,
                platformName: platform.key,
                probability: platform.value,
                rank: index + 1
            )
        }
    }

    static func probabilityFingerprint(_ probabilities: [String: Double]) -> String {
        probabilities
            .sorted { $0.key < $1.key }
            .map { "\($0.key)=\(String($0.value.bitPattern, radix: 16))" }
            .joined(separator: "|")
    }

    private static func platformNumber(from platformName: String) -> Int {
        let components = platformName.components(
            separatedBy: CharacterSet.decimalDigits.inverted
        )
        let firstNumber = components.first { !$0.isEmpty }
        return Int(firstNumber ?? "999") ?? 999
    }

    var trackLabel: String {
        platformName.contains("&") ? "Tracks \(platformName)" : "Track \(platformName)"
    }

    var percentageText: String {
        "\(Int((probability * 100).rounded()))%"
    }
    
    var displayText: String {
        if isOthersGroup {
            return "Others"
        }
        // Show "Tracks" prefix for all segments >=15%
        return "Tracks\n\(platformName)"
    }
    
    var topLabelText: String {
        if isOthersGroup {
            return "Others"
        }
        return "Tracks \(platformName)"
    }
    
    var color: Color {
        if isOthersGroup {
            return Color(white: 0.55).opacity(0.6)
        }

        // All segments now use same opacity
        return Color(red: 1.0, green: 0.584, blue: 0.0).opacity(0.3)
    }
    
    var labelPosition: TrackLabelPosition {
        if isOthersGroup {
            return .inside
        }
        
        // Show labels for segments with >= 15% probability
        if probability >= 0.15 {
            return .inside
        } else {
            return .none
        }
    }
    
    var labelFont: Font {
        if isOthersGroup {
            return .caption2
        }
        // Use size 10 font (between size 9 and caption2) for all segments >= 15%
        return .system(size: 10, weight: .medium)
    }
}

extension Array where Element == TrackPredictionSegment {
    var sortedByProbability: [TrackPredictionSegment] {
        sorted { first, second in
            if first.probability == second.probability {
                return first.rank < second.rank
            }
            return first.probability > second.probability
        }
    }

    /// No track is likely enough to call; the card says "No clear favorite"
    /// instead of drawing the bar.
    var hasOnlyLowConfidencePredictions: Bool {
        !isEmpty && allSatisfy { $0.probability < 0.17 }
    }

    var accessibilitySummary: String {
        let rankedSegments = sortedByProbability
        let leadingSummary = rankedSegments
            .prefix(3)
            .map { "\($0.trackLabel), \($0.percentageText)" }
            .joined(separator: ", ")
        let remainingCount = rankedSegments.count - Swift.min(rankedSegments.count, 3)
        guard remainingCount > 0 else { return leadingSummary }
        return "\(leadingSummary), and \(remainingCount) more"
    }
}

enum TrackLabelPosition {
    case inside
    case above
    case none
}

// MARK: - Penn Station Waiting Link
struct PennStationWaitingLink: View {
    let isAmtrak: Bool
    @State private var showingGuide = false

    var body: some View {
        HStack {
            Spacer()
            Button(action: {
                UIImpactFeedbackGenerator(style: .light).impactOccurred()
                showingGuide = true
            }) {
                Text("where should I wait?")
                    .font(TrackRatTheme.Typography.caption)
                    .fontWeight(.medium)
                    .textProtected()
                    .foregroundColor(.white)
                    .padding(.vertical, 6)
                    .padding(.horizontal, 10)
                    .background(
                        RoundedRectangle(cornerRadius: 20)
                            .fill(Color.black.opacity(0.9))
                    )
            }
            .buttonStyle(.plain)
            Spacer()
        }
        .padding(.top, 8)
        .sheet(isPresented: $showingGuide) {
            PennStationGuideView(isAmtrak: isAmtrak)
        }
    }
}

// MARK: - Prediction Explanation Sheet
struct PredictionExplanationSheet: View {
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                // Content
                ScrollView {
                    VStack(alignment: .leading, spacing: 20) {
                        // Header with emoji
                        HStack {
                            Spacer()
                            VStack(spacing: 8) {
                                Text("🐀✨")
                                    .font(.system(size: 56))
                                Text("Arrival Time Forecasts")
                                    .font(.title2)
                                    .fontWeight(.semibold)
                                    .foregroundColor(.white)
                            }
                            Spacer()
                        }
                        .padding(.top, 24)

                        // Explanation
                        VStack(alignment: .leading, spacing: 16) {
                            Text("What is this?")
                                .font(.headline)
                                .foregroundColor(.white)

                            Text("TrackRat looks at the progress of trains immediately ahead of you to predict your arrival times at each station on your journey.")
                                .font(.body)
                                .foregroundColor(.white.opacity(0.7))
                                .fixedSize(horizontal: false, vertical: true)

                            Text("This is used in combination with any delay predictions from the transit service.")
                                .font(.body)
                                .foregroundColor(.white.opacity(0.7))
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .padding(.horizontal, 20)
                        .padding(.bottom, 20)
                    }
                }
            }
            .background(.ultraThinMaterial)
        }
        .presentationDetents([.medium])
        .presentationDragIndicator(.visible)
        .legacyPresentationBackground(.ultraThinMaterial)
        .preferredColorScheme(.dark)
    }
}

#Preview {
    NavigationStack {
        TrainDetailsView(trainId: 1)
            .environmentObject(AppState())
    }
}
