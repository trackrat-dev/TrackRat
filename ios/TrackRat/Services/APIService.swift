import Foundation
import Combine

// MARK: - Clean API Service for V2 Backend
final class APIService: ObservableObject {
    static let shared = APIService()

    private var baseURL: String
    private let session: URLSession
    private let storageService = StorageService()

    // Configuration constants
    // PERFORMANCE: Reduced from 1000 to 50 to minimize payload size and parsing time.
    // The app filters to 6-hour window anyway, and pagination can be added later if needed.
    private static let DEPARTURE_LIMIT = "50"
    // PERFORMANCE: Configure shorter timeout (15s) instead of default 60s
    private static let REQUEST_TIMEOUT: TimeInterval = 15
    // PERFORMANCE: Retry configuration for transient failures
    private static let MAX_RETRIES = 2
    private static let RETRY_DELAY_BASE: TimeInterval = 1.0

    init() {
        let environment = storageService.loadServerEnvironment()
        self.baseURL = environment.baseURL

        // PERFORMANCE: Configure URLSession with shorter timeout
        let configuration = URLSessionConfiguration.default
        configuration.timeoutIntervalForRequest = APIService.REQUEST_TIMEOUT
        configuration.timeoutIntervalForResource = APIService.REQUEST_TIMEOUT * 2
        self.session = URLSession(configuration: configuration)
    }

    // MARK: - Retry Logic

    /// Execute a request with automatic retry on transient failures
    private func executeWithRetry<T>(
        operation: @escaping () async throws -> T,
        retries: Int = MAX_RETRIES
    ) async throws -> T {
        var lastError: Error?
        var attempt = 0

        while attempt <= retries {
            do {
                return try await operation()
            } catch {
                lastError = error

                // Only retry on network/timeout errors, not on HTTP errors
                let shouldRetry = isRetryableError(error) && attempt < retries
                if shouldRetry {
                    attempt += 1
                    let delay = APIService.RETRY_DELAY_BASE * pow(2.0, Double(attempt - 1))
                    print("⚠️ Request failed, retrying in \(delay)s (attempt \(attempt)/\(retries)): \(error.localizedDescription)")
                    try await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
                } else {
                    throw error
                }
            }
        }

        throw lastError ?? APIError.noData
    }

    /// Determine if an error is retryable (transient network issues, including 5xx responses)
    private func isRetryableError(_ error: Error) -> Bool {
        if let urlError = error as? URLError {
            switch urlError.code {
            case .timedOut, .networkConnectionLost, .notConnectedToInternet,
                 .cannotConnectToHost, .cannotFindHost:
                return true
            default:
                return false
            }
        }
        if let apiError = error as? APIError, case .serverError = apiError {
            return true
        }
        return false
    }

    /// Throw a typed `APIError` for non-2xx HTTP responses, so callers get a consistent
    /// server-error/not-found/invalid-parameters state instead of attempting to decode
    /// an error body as a success response.
    func validate(_ response: URLResponse) throws {
        guard let httpResponse = response as? HTTPURLResponse else { return }
        if httpResponse.statusCode == 404 {
            throw APIError.notFound
        }
        if httpResponse.statusCode >= 500 {
            throw APIError.serverError
        }
        if httpResponse.statusCode >= 400 {
            throw APIError.invalidParameters
        }
    }

    func updateServerEnvironment(_ environment: ServerEnvironment) {
        self.baseURL = environment.baseURL
    }
    
    private let decoder: JSONDecoder = {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom { decoder throws -> Date in
            let container = try decoder.singleValueContainer()
            let dateString = try container.decode(String.self)
            if let date = Date.fromISO8601(dateString) {
                return date
            }
            throw DecodingError.dataCorruptedError(in: container, debugDescription: "Cannot decode date string \(dateString)")
        }
        return decoder
    }()

    /// For a future `selectedDate`, anchor the backend's limit-50 window at
    /// 5 AM ET so high-frequency providers (e.g. SUBWAY) don't fill the result
    /// set with pre-dawn trains while still showing the full daytime schedule.
    /// Returns nil for today or past dates so the existing behavior is unchanged.
    static func timeFromForFutureDate(_ selectedDate: Date, now: Date = Date()) -> Date? {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York") ?? .current
        guard let selectedStart = calendar.dateInterval(of: .day, for: selectedDate)?.start,
              let todayStart = calendar.dateInterval(of: .day, for: now)?.start,
              selectedStart > todayStart else {
            return nil
        }
        return calendar.date(bySettingHour: 5, minute: 0, second: 0, of: selectedStart)
    }

    // MARK: - Train Search

    struct DepartureSearchResult {
        let trains: [TrainV2]
        let hasDirectRoute: Bool
    }

    func searchTrainsWithRouteInfo(fromStationCode: String, toStationCode: String? = nil, date: Date? = nil, dataSources: Set<TrainSystem>? = nil) async throws -> DepartureSearchResult {
        guard var components = URLComponents(string: "\(baseURL)/v2/trains/departures") else {
            throw APIError.invalidURL
        }

        var queryItems = [
            URLQueryItem(name: "from", value: fromStationCode),
            URLQueryItem(name: "limit", value: APIService.DEPARTURE_LIMIT),
            URLQueryItem(name: "hide_departed", value: "true")
        ]

        if let toStationCode = toStationCode {
            queryItems.append(URLQueryItem(name: "to", value: toStationCode))
        }

        if let date = date {
            let formatter = DateFormatter()
            formatter.dateFormat = "yyyy-MM-dd"
            formatter.timeZone = TimeZone(identifier: "America/New_York")
            queryItems.append(URLQueryItem(name: "date", value: formatter.string(from: date)))
        }

        if let dataSources = dataSources, !dataSources.isEmpty {
            queryItems.append(URLQueryItem(name: "data_sources", value: dataSources.apiDataSources))
        }

        components.queryItems = queryItems

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            do {
                let response = try self.decoder.decode(V2DeparturesResponse.self, from: data)
                let adaptedTrains = response.departures.map { self.adaptV2DepartureToTrainV2($0) }
                return DepartureSearchResult(trains: adaptedTrains, hasDirectRoute: response.hasDirectRoute)
            } catch {
                print("🔴 V2 DECODING ERROR (searchTrainsWithRouteInfo): \(error)")
                if let jsonString = String(data: data, encoding: .utf8) {
                    print("🔴 RAW DATA: \(jsonString.prefix(500))")
                }
                throw APIError.decodingError
            }
        }
    }

    func searchTrains(fromStationCode: String, toStationCode: String? = nil, date: Date? = nil, dataSources: Set<TrainSystem>? = nil) async throws -> [TrainV2] {
        let result = try await searchTrainsWithRouteInfo(
            fromStationCode: fromStationCode,
            toStationCode: toStationCode,
            date: date,
            dataSources: dataSources
        )
        return result.trains
    }

    /// Fetch recently-departed trains from origin -> destination, sorted most-recent-first.
    /// Includes cancellations and completed journeys within the given window.
    func searchRecentTrains(fromStationCode: String, toStationCode: String? = nil, windowMinutes: Int = 120, dataSources: Set<TrainSystem>? = nil) async throws -> [TrainV2] {
        guard var components = URLComponents(string: "\(baseURL)/v2/trains/recent-departures") else {
            throw APIError.invalidURL
        }

        var queryItems = [
            URLQueryItem(name: "from", value: fromStationCode),
            URLQueryItem(name: "window_minutes", value: String(windowMinutes)),
            URLQueryItem(name: "limit", value: APIService.DEPARTURE_LIMIT),
        ]

        if let toStationCode = toStationCode {
            queryItems.append(URLQueryItem(name: "to", value: toStationCode))
        }

        if let dataSources = dataSources, !dataSources.isEmpty {
            queryItems.append(URLQueryItem(name: "data_sources", value: dataSources.apiDataSources))
        }

        components.queryItems = queryItems

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)
            do {
                let response = try self.decoder.decode(V2DeparturesResponse.self, from: data)
                return response.departures.map { self.adaptV2DepartureToTrainV2($0) }
            } catch {
                print("🔴 V2 DECODING ERROR (searchRecentTrains): \(error)")
                if let jsonString = String(data: data, encoding: .utf8) {
                    print("🔴 RAW DATA: \(jsonString.prefix(500))")
                }
                throw APIError.decodingError
            }
        }
    }

    // MARK: - Service Alerts

    func fetchServiceAlerts(dataSource: String) async throws -> [V2ServiceAlert] {
        guard var components = URLComponents(string: "\(baseURL)/v2/alerts/service") else {
            throw APIError.invalidURL
        }

        components.queryItems = [
            URLQueryItem(name: "data_source", value: dataSource)
        ]

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)
            do {
                let response = try self.decoder.decode(V2ServiceAlertsResponse.self, from: data)
                return response.alerts
            } catch {
                print("🔴 DECODING ERROR (fetchServiceAlerts): \(error)")
                throw APIError.decodingError
            }
        }
    }

    // MARK: - Route Preferences

    func fetchRoutePreference(deviceId: String, from: String, to: String) async throws -> RoutePreferenceResponse {
        guard var components = URLComponents(string: "\(baseURL)/v2/routes/preferences") else {
            throw APIError.invalidURL
        }
        components.queryItems = [
            URLQueryItem(name: "device_id", value: deviceId),
            URLQueryItem(name: "from", value: from),
            URLQueryItem(name: "to", value: to),
        ]
        guard let url = components.url else {
            throw APIError.invalidURL
        }
        let (data, urlResponse) = try await session.data(from: url)
        try validate(urlResponse)
        do {
            return try decoder.decode(RoutePreferenceResponse.self, from: data)
        } catch {
            print("🔴 DECODING ERROR (fetchRoutePreference): \(error)")
            throw APIError.decodingError
        }
    }

    func saveRoutePreference(deviceId: String, from: String, to: String, enabledSystems: [String: [String]]) async throws {
        guard let url = URL(string: "\(baseURL)/v2/routes/preferences") else {
            throw APIError.invalidURL
        }
        var request = URLRequest(url: url)
        request.httpMethod = "PUT"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")

        let body: [String: Any] = [
            "device_id": deviceId,
            "from_station_code": from,
            "to_station_code": to,
            "enabled_systems": enabledSystems,
        ]
        request.httpBody = try JSONSerialization.data(withJSONObject: body)

        let (_, urlResponse) = try await session.data(for: request)
        try validate(urlResponse)
    }

    // MARK: - Trip Search

    func searchTrips(fromStationCode: String, toStationCode: String, date: Date? = nil, dataSources: Set<TrainSystem>? = nil) async throws -> [TripOption] {
        guard var components = URLComponents(string: "\(baseURL)/v2/trips/search") else {
            throw APIError.invalidURL
        }

        var queryItems = [
            URLQueryItem(name: "from", value: fromStationCode),
            URLQueryItem(name: "to", value: toStationCode),
            URLQueryItem(name: "limit", value: APIService.DEPARTURE_LIMIT),
            URLQueryItem(name: "hide_departed", value: "true")
        ]

        if let date = date {
            let dateFormatter = DateFormatter()
            dateFormatter.dateFormat = "yyyy-MM-dd"
            dateFormatter.timeZone = TimeZone(identifier: "America/New_York")
            queryItems.append(URLQueryItem(name: "date", value: dateFormatter.string(from: date)))

            // For future dates, anchor the backend's `limit` window to the
            // user's current time-of-day on the selected day. Without this,
            // high-frequency providers (e.g. SUBWAY) return only the pre-dawn
            // sliver of the day because all 50 returned trains fall before sunrise.
            if let futureTimeFrom = Self.timeFromForFutureDate(date) {
                let isoFormatter = ISO8601DateFormatter()
                isoFormatter.formatOptions = [.withInternetDateTime]
                queryItems.append(URLQueryItem(name: "time_from", value: isoFormatter.string(from: futureTimeFrom)))
            }
        }

        if let dataSources = dataSources, !dataSources.isEmpty {
            queryItems.append(URLQueryItem(name: "data_sources", value: dataSources.apiDataSources))
        }

        components.queryItems = queryItems

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        print("🔵 DEBUG API: Searching trips from URL: \(url)")

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            do {
                let response = try self.decoder.decode(V2TripSearchResponse.self, from: data)
                print("🔵 DEBUG API: Decoded \(response.trips.count) trip options (search_type: \(response.metadata?.searchType ?? "unknown"))")

                return response.trips.map { self.adaptV2TripOption($0) }
            } catch {
                print("🔴 V2 DECODING ERROR (searchTrips): \(error)")
                if let jsonString = String(data: data, encoding: .utf8) {
                    print("🔴 RAW DATA: \(jsonString.prefix(500))")
                }
                throw APIError.decodingError
            }
        }
    }

    // MARK: - Train Details

    func fetchTrainDetails(id: String, fromStationCode: String? = nil, date: Date? = nil, dataSource: String? = nil) async throws -> TrainV2 {
        var components = URLComponents(string: "\(baseURL)/v2/trains/\(id)")!

        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd"
        formatter.timeZone = TimeZone(identifier: "America/New_York")

        let queryDate = date ?? Date()
        var queryItems = [
            URLQueryItem(name: "date", value: formatter.string(from: queryDate)),
            URLQueryItem(name: "include_predictions", value: "true")
        ]

        // Pass the user's origin station to filter out meaningless predictions
        // Only pass if not nil and not empty
        if let fromStation = fromStationCode, !fromStation.isEmpty {
            queryItems.append(URLQueryItem(name: "from_station", value: fromStation))
        }

        // Pass data source to filter to specific transit system (NJT, AMTRAK, PATH, PATCO)
        // This avoids ambiguity when train IDs collide between systems
        if let source = dataSource, !source.isEmpty {
            queryItems.append(URLQueryItem(name: "data_source", value: source))
        }

        components.queryItems = queryItems
        
        guard let url = components.url else {
            throw APIError.invalidURL
        }

        // PERFORMANCE: Use retry logic for transient network failures
        return try await executeWithRetry {
            let (data, response) = try await self.session.data(from: url)

            if let httpResponse = response as? HTTPURLResponse {
                // 404 maps to .noData (not .notFound) because callers key off it
                // specifically to show "Train not found" (TrainDetailsView, DeparturePickerView).
                // Every other non-2xx status routes through the same mapping as validate(_:).
                if httpResponse.statusCode == 404 {
                    throw APIError.noData
                }
                if httpResponse.statusCode >= 500 {
                    throw APIError.serverError
                }
                if httpResponse.statusCode >= 400 {
                    throw APIError.invalidParameters
                }
            }

            do {
                let detailsResponse = try self.decoder.decode(V2TrainDetailsResponse.self, from: data)
                return self.adaptV2TrainDetailsToTrainV2(detailsResponse.train, fromStationCode: fromStationCode, trackPrediction: detailsResponse.trackPrediction)
            } catch {
                print("🔴 V2 DECODING ERROR (fetchTrainDetails for id: \(id)): \(error)")
                throw APIError.decodingError
            }
        }
    }
    
    // MARK: - Train by Number
    
    func fetchTrainByNumber(_ number: String, fromStationCode: String? = nil) async throws -> TrainV2 {
        // V2 backend doesn't support search by train number in list endpoint
        // So we try to fetch details directly
        return try await fetchTrainDetails(id: number, fromStationCode: fromStationCode)
    }
    
    // MARK: - Flexible Train Details

    func fetchTrainDetailsFlexible(id: String? = nil, trainId: String? = nil, fromStationCode: String? = nil, date: Date? = nil, dataSource: String? = nil) async throws -> TrainV2 {
        let trainNumber = id ?? trainId ?? ""
        return try await fetchTrainDetails(id: trainNumber, fromStationCode: fromStationCode, date: date, dataSource: dataSource)
    }
    
    // MARK: - Historical Data (Simplified for V2)
    
    func fetchHistoricalData(for train: TrainV2, fromStationCode: String, toStationCode: String, includeRouteTrains: Bool = false) async throws -> HistoricalData {
        var urlString = "\(baseURL)/v2/trains/\(train.trainId)/history?days=365&from_station=\(fromStationCode)&to_station=\(toStationCode)"
        if includeRouteTrains {
            urlString += "&include_route_trains=true"
        }
        guard let url = URL(string: urlString) else {
            throw APIError.invalidURL
        }

        print("📊 Fetching historical data from: \(url)")

        // Define response structure for V2 history endpoint
        struct V2HistoryResponse: Decodable {
            let trainId: String
            let statistics: V2Statistics
            let routeStatistics: V2Statistics?
            let dataSource: String?

            struct V2Statistics: Decodable {
                let totalJourneys: Int
                let onTimePercentage: Double
                let averageDelayMinutes: Double
                let cancellationRate: Double
                let delayBreakdown: DelayBreakdown?
                let trackUsage: [String: Int]?

                struct DelayBreakdown: Decodable {
                    let onTime: Int
                    let slight: Int
                    let significant: Int
                    let major: Int

                    private enum CodingKeys: String, CodingKey {
                        case onTime = "on_time"
                        case slight
                        case significant
                        case major
                    }
                }

                private enum CodingKeys: String, CodingKey {
                    case totalJourneys = "total_journeys"
                    case onTimePercentage = "on_time_percentage"
                    case averageDelayMinutes = "average_delay_minutes"
                    case cancellationRate = "cancellation_rate"
                    case delayBreakdown = "delay_breakdown"
                    case trackUsage = "track_usage"
                }
            }

            private enum CodingKeys: String, CodingKey {
                case trainId = "train_id"
                case statistics
                case routeStatistics = "route_statistics"
                case dataSource = "data_source"
            }
        }

        let response: V2HistoryResponse = try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            if let jsonString = String(data: data, encoding: .utf8) {
                print("📊 Raw historical data response: \(jsonString.prefix(500))...")
            }

            do {
                return try self.decoder.decode(V2HistoryResponse.self, from: data)
            } catch {
                print("❌ Failed to decode historical data: \(error)")
                throw APIError.decodingError
            }
        }
        
        // Transform V2 response to iOS HistoricalData model
        var trainStats: DelayStats? = nil
        var trainTrackStats: TrackStats? = nil
        var routeStats: DelayStats? = nil
        var routeTrackStats: TrackStats? = nil
        
        // Create delay stats if we have delay breakdown
        if let breakdown = response.statistics.delayBreakdown {
            trainStats = DelayStats(
                onTime: breakdown.onTime,
                slight: breakdown.slight,
                significant: breakdown.significant,
                major: breakdown.major,
                total: response.statistics.totalJourneys,
                avgDelay: Int(response.statistics.averageDelayMinutes.rounded())
            )
        }
        
        // Create track stats if we have track usage data
        if let trackUsage = response.statistics.trackUsage, !trackUsage.isEmpty {
            let tracks = trackUsage
                .sorted { $0.value > $1.value }  // Sort by usage percentage descending
                .map { (track: $0.key, percentage: $0.value, count: Int(Double(response.statistics.totalJourneys) * Double($0.value) / 100)) }
            
            trainTrackStats = TrackStats(
                tracks: tracks,
                total: response.statistics.totalJourneys
            )
        }
        
        // Create route delay stats if we have route statistics
        if let routeStatistics = response.routeStatistics,
           let breakdown = routeStatistics.delayBreakdown {
            routeStats = DelayStats(
                onTime: breakdown.onTime,
                slight: breakdown.slight,
                significant: breakdown.significant,
                major: breakdown.major,
                total: routeStatistics.totalJourneys,
                avgDelay: Int(routeStatistics.averageDelayMinutes.rounded())
            )
        }
        
        // Create route track stats if we have route track usage data
        if let routeStatistics = response.routeStatistics,
           let trackUsage = routeStatistics.trackUsage, !trackUsage.isEmpty {
            let tracks = trackUsage
                .sorted { $0.value > $1.value }  // Sort by usage percentage descending
                .map { (track: $0.key, percentage: $0.value, count: Int(Double(routeStatistics.totalJourneys) * Double($0.value) / 100)) }
            
            routeTrackStats = TrackStats(
                tracks: tracks,
                total: routeStatistics.totalJourneys
            )
        }
        
        return HistoricalData(
            trainStats: trainStats,
            lineStats: nil,  // Not provided by backend
            destinationStats: nil,  // Not provided by backend
            trainTrackStats: trainTrackStats,
            lineTrackStats: nil,  // Not provided by backend
            destinationTrackStats: nil,  // Not provided by backend
            routeStats: routeStats,
            routeTrackStats: routeTrackStats,
            dataSource: response.dataSource
        )
    }
    
    // MARK: - Route Historical Data
    
    func fetchRouteHistoricalData(
        from: String,
        to: String,
        dataSource: String,
        highlightTrain: String? = nil,
        days: Int = 365,
        hours: Int? = nil,
        lines: [String]? = nil
    ) async throws -> RouteHistoricalData {
        var urlComponents = URLComponents(string: "\(baseURL)/v2/routes/history")!
        urlComponents.queryItems = [
            URLQueryItem(name: "from_station", value: from),
            URLQueryItem(name: "to_station", value: to),
            URLQueryItem(name: "data_source", value: dataSource),
            URLQueryItem(name: "days", value: String(days))
        ]

        if let hours = hours {
            urlComponents.queryItems?.append(URLQueryItem(name: "hours", value: String(hours)))
        }

        if let highlightTrain = highlightTrain {
            urlComponents.queryItems?.append(URLQueryItem(name: "highlight_train", value: highlightTrain))
        }

        if let lines = lines, !lines.isEmpty {
            urlComponents.queryItems?.append(URLQueryItem(name: "lines", value: lines.joined(separator: ",")))
        }
        
        guard let url = urlComponents.url else {
            throw APIError.invalidURL
        }
        
        // Define response structure for route history endpoint
        struct RouteHistoryResponse: Decodable {
            let route: RouteInfo
            let aggregateStats: AggregateStats
            let highlightedTrain: HighlightedTrainStats?
            
            struct RouteInfo: Decodable {
                let fromStation: String
                let toStation: String
                let totalTrains: Int
                let dataSource: String
                let baselineTrainCount: Double?

                private enum CodingKeys: String, CodingKey {
                    case fromStation = "from_station"
                    case toStation = "to_station"
                    case totalTrains = "total_trains"
                    case dataSource = "data_source"
                    case baselineTrainCount = "baseline_train_count"
                }
            }
            
            struct AggregateStats: Decodable {
                let onTimePercentage: Double?
                let onTimeSource: String?
                let averageDelayMinutes: Double?
                let averageDepartureDelayMinutes: Double?
                let cancellationRate: Double
                let delayBreakdown: DelayBreakdown?
                let trackUsageAtOrigin: [String: Int]

                private enum CodingKeys: String, CodingKey {
                    case onTimePercentage = "on_time_percentage"
                    case onTimeSource = "on_time_source"
                    case averageDelayMinutes = "average_delay_minutes"
                    case averageDepartureDelayMinutes = "average_departure_delay_minutes"
                    case cancellationRate = "cancellation_rate"
                    case delayBreakdown = "delay_breakdown"
                    case trackUsageAtOrigin = "track_usage_at_origin"
                }
            }

            struct HighlightedTrainStats: Decodable {
                let trainId: String
                let onTimePercentage: Double?
                let onTimeSource: String?
                let averageDelayMinutes: Double?
                let averageDepartureDelayMinutes: Double?
                let delayBreakdown: DelayBreakdown?
                let trackUsageAtOrigin: [String: Int]

                private enum CodingKeys: String, CodingKey {
                    case trainId = "train_id"
                    case onTimePercentage = "on_time_percentage"
                    case onTimeSource = "on_time_source"
                    case averageDelayMinutes = "average_delay_minutes"
                    case averageDepartureDelayMinutes = "average_departure_delay_minutes"
                    case delayBreakdown = "delay_breakdown"
                    case trackUsageAtOrigin = "track_usage_at_origin"
                }
            }
            
            struct DelayBreakdown: Decodable {
                let onTime: Int
                let slight: Int
                let significant: Int
                let major: Int
                
                private enum CodingKeys: String, CodingKey {
                    case onTime = "on_time"
                    case slight
                    case significant
                    case major
                }
            }
            
            private enum CodingKeys: String, CodingKey {
                case route
                case aggregateStats = "aggregate_stats"
                case highlightedTrain = "highlighted_train"
            }
        }
        
        let response: RouteHistoryResponse = try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            do {
                return try self.decoder.decode(RouteHistoryResponse.self, from: data)
            } catch {
                print("❌ Failed to decode route historical data: \(error)")
                throw APIError.decodingError
            }
        }
        
        // Transform to RouteHistoricalData model
        return RouteHistoricalData(
            route: RouteHistoricalData.RouteInfo(
                fromStation: response.route.fromStation,
                toStation: response.route.toStation,
                totalTrains: response.route.totalTrains,
                dataSource: response.route.dataSource,
                baselineTrainCount: response.route.baselineTrainCount
            ),
            aggregateStats: RouteHistoricalData.Stats(
                onTimePercentage: response.aggregateStats.onTimePercentage,
                onTimeSource: response.aggregateStats.onTimeSource,
                averageDelayMinutes: response.aggregateStats.averageDelayMinutes,
                averageDepartureDelayMinutes: response.aggregateStats.averageDepartureDelayMinutes ?? 0,
                cancellationRate: response.aggregateStats.cancellationRate,
                delayBreakdown: response.aggregateStats.delayBreakdown.map {
                    RouteHistoricalData.DelayBreakdown(
                        onTime: $0.onTime, slight: $0.slight,
                        significant: $0.significant, major: $0.major
                    )
                },
                trackUsageAtOrigin: response.aggregateStats.trackUsageAtOrigin
            ),
            highlightedTrain: response.highlightedTrain.map { highlighted in
                RouteHistoricalData.Stats(
                    onTimePercentage: highlighted.onTimePercentage,
                    onTimeSource: highlighted.onTimeSource,
                    averageDelayMinutes: highlighted.averageDelayMinutes,
                    averageDepartureDelayMinutes: highlighted.averageDepartureDelayMinutes ?? 0,
                    cancellationRate: 0.0, // Not provided for individual trains
                    delayBreakdown: highlighted.delayBreakdown.map {
                        RouteHistoricalData.DelayBreakdown(
                            onTime: $0.onTime, slight: $0.slight,
                            significant: $0.significant, major: $0.major
                        )
                    },
                    trackUsageAtOrigin: highlighted.trackUsageAtOrigin
                )
            }
        )
    }
    
    // MARK: - Congestion Data
    
    func fetchCongestionData(timeWindowHours: Int = 2, systems: Set<TrainSystem>? = nil) async throws -> CongestionMapResponse {
        return try await fetchCongestionData(timeWindowHours: timeWindowHours, maxPerSegment: 100, dataSource: nil, systems: systems)
    }
    
    // MARK: - Push Notification Registration
    
    /// Register device token for push notifications
    func registerDeviceToken(_ token: String) async throws {
        let url = URL(string: "\(baseURL)/notifications/device-tokens")!
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let payload = [
            "device_token": token,
            "platform": "ios",
            "timestamp": ISO8601DateFormatter().string(from: Date())
        ]
        
        request.httpBody = try JSONSerialization.data(withJSONObject: payload)
        
        do {
            let (_, response) = try await session.data(for: request)

            if let httpResponse = response as? HTTPURLResponse {
                print("📱 Device token registration response: \(httpResponse.statusCode)")
            }
            try validate(response)

            print("✅ Device token registered successfully")
        } catch {
            print("❌ Failed to register device token: \(error)")
            throw error
        }
    }
    
    // MARK: - Live Activity Registration
    
    struct LiveActivityTokenRequest: Codable {
        let trainId: String
        let pushToken: String
        let deviceToken: String?
        let userOriginStationCode: String?
        let userDestinationStationCode: String?
        
        enum CodingKeys: String, CodingKey {
            case trainId = "train_id"
            case pushToken = "push_token"
            case deviceToken = "device_token"
            case userOriginStationCode = "user_origin_station_code"
            case userDestinationStationCode = "user_destination_station_code"
        }
    }
    
    func registerLiveActivity(
        trainId: String,
        pushToken: String,
        deviceToken: String?,
        userOrigin: String?,
        userDestination: String?
    ) async throws {
        let url = URL(string: "\(baseURL)/notifications/live-activities/register")!
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.addValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let requestBody = LiveActivityTokenRequest(
            trainId: trainId,
            pushToken: pushToken,
            deviceToken: deviceToken,
            userOriginStationCode: userOrigin,
            userDestinationStationCode: userDestination
        )
        
        do {
            request.httpBody = try JSONEncoder().encode(requestBody)
        } catch {
            print("Failed to encode request body: \(error)")
            throw APIError.encodingError
        }
        
        let (data, response) = try await session.data(for: request)

        if let httpResponse = response as? HTTPURLResponse {
            print("📱 Live Activity token registration response: \(httpResponse.statusCode)")

            if let responseString = String(data: data, encoding: .utf8) {
                print("📱 Live Activity registration response body: \(responseString)")
            }
        }
        try validate(response)

        print("✅ Live Activity token registered for train \(trainId)")
    }
    
    // MARK: - Live Activity Token Registration (V2)
    
    /// Body of `POST /v2/live-activities/register`.
    struct LiveActivityRegisterRequest: Encodable {
        let push_token: String
        let activity_id: String
        let train_number: String
        let origin_code: String
        let destination_code: String
        /// Disambiguates trains that share an ID across transit systems.
        let data_source: String?
        /// The run being followed, as its ET service day ("yyyy-MM-dd"). Overnight
        /// runs are dated by their own departure, so at 23:45 the train number alone
        /// names this morning's completed run instead of tonight's (issue #2046).
        /// Omitted when unknown; the backend then falls back to its date window.
        let journey_date: String?

        init(pushToken: String, activityId: String, trainNumber: String, originCode: String, destinationCode: String, dataSource: String?, journeyDate: Date?) {
            push_token = pushToken
            activity_id = activityId
            train_number = trainNumber
            origin_code = originCode
            destination_code = destinationCode
            data_source = (dataSource?.isEmpty ?? true) ? nil : dataSource
            journey_date = journeyDate.map { DateFormatter.easternDay.string(from: $0) }
        }

        init(pushToken: String, activityId: String, train: TrainV2, originCode: String, destinationCode: String) {
            self.init(
                pushToken: pushToken,
                activityId: activityId,
                trainNumber: train.trainId,
                originCode: originCode,
                destinationCode: destinationCode,
                dataSource: train.dataSource,
                journeyDate: train.journeyDate
            )
        }

        init(pushToken: String, activityId: String, attributes: TrainActivityAttributes) {
            self.init(
                pushToken: pushToken,
                activityId: activityId,
                trainNumber: attributes.trainId,
                originCode: attributes.originStationCode,
                destinationCode: attributes.destinationStationCode,
                dataSource: attributes.dataSource,
                journeyDate: attributes.journeyDate
            )
        }
    }

    func registerLiveActivityToken(_ body: LiveActivityRegisterRequest) async throws {
        // Create V2 endpoint
        let endpoint = "/v2/live-activities/register"
        guard let url = URL(string: "\(baseURL)\(endpoint)") else {
            throw APIError.invalidURL
        }

        // Create request
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        
        let encoder = JSONEncoder()
        request.httpBody = try encoder.encode(body)
        
        #if DEBUG
        print("📱 Registering Live Activity token (V2):")
        print("  Token: \(body.push_token.prefix(10))...")
        print("  Train: \(body.train_number) on \(body.journey_date ?? "unknown date")")
        print("  Route: \(body.origin_code) → \(body.destination_code)")
        #endif
        
        let (_, response) = try await session.data(for: request)
        try validate(response)

        print("✅ Live Activity token registered for train \(body.train_number)")
    }
    
    func unregisterLiveActivityToken(pushToken: String) async throws {
        // Create V2 endpoint
        let endpoint = "/v2/live-activities/\(pushToken)"
        guard let url = URL(string: "\(baseURL)\(endpoint)") else {
            throw APIError.invalidURL
        }
        
        // Create request
        var request = URLRequest(url: url)
        request.httpMethod = "DELETE"
        
        let (_, response) = try await session.data(for: request)
        
        if let httpResponse = response as? HTTPURLResponse {
            if httpResponse.statusCode != 200 && httpResponse.statusCode != 404 {
                throw APIError.invalidParameters
            }
        }
        
        print("✅ Live Activity token unregistered")
    }
    
    // MARK: - Occupied Tracks
    
    func fetchOccupiedTracks(stationCode: String) async throws -> V2OccupiedTracksResponse {
        let components = URLComponents(string: "\(baseURL)/v2/trains/stations/\(stationCode)/tracks/occupied")!
        
        guard let url = components.url else {
            throw APIError.invalidURL
        }
        
        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            do {
                return try self.decoder.decode(V2OccupiedTracksResponse.self, from: data)
            } catch {
                print("🔴 V2 DECODING ERROR (fetchOccupiedTracks for station: \(stationCode)): \(error)")
                if let jsonString = String(data: data, encoding: .utf8) {
                    print("🔴 RAW DATA: \(jsonString.prefix(500))")
                }
                throw APIError.decodingError
            }
        }
    }
    
    
    // MARK: - Congestion Data
    
    func fetchCongestionData(timeWindowHours: Int = 2, maxPerSegment: Int = 100, dataSource: String? = nil, systems: Set<TrainSystem>? = nil) async throws -> CongestionMapResponse {
        var components = URLComponents(string: "\(baseURL)/v2/routes/congestion")!
        components.queryItems = [
            URLQueryItem(name: "time_window_hours", value: String(timeWindowHours)),
            URLQueryItem(name: "max_per_segment", value: String(maxPerSegment))
        ]

        if let systems = systems, !systems.isEmpty {
            // Use the newer multi-system parameter for server-side filtering
            components.queryItems?.append(URLQueryItem(name: "systems", value: systems.commaSeparated))
        } else if let dataSource = dataSource {
            components.queryItems?.append(URLQueryItem(name: "data_source", value: dataSource))
        }
        
        guard let url = components.url else {
            throw APIError.invalidURL
        }
        
        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            do {
                return try self.decoder.decode(CongestionMapResponse.self, from: data)
            } catch {
                print("🔴 DECODING ERROR (fetchCongestionData): \(error)")
                if let jsonString = String(data: data, encoding: .utf8) {
                    print("🔴 RAW DATA: \(jsonString.prefix(500))")
                }
                throw APIError.decodingError
            }
        }
    }
    
    // MARK: - Operations Summary

    /// Fetch operations summary for network, route, or train scope
    /// - Parameters:
    ///   - scope: Summary scope (network, route, or train)
    ///   - fromStation: Origin station code (required for route, optional for train)
    ///   - toStation: Destination station code (required for route)
    ///   - trainId: Train ID (required for train scope)
    ///   - dataSource: Optional filter by NJT or AMTRAK
    /// - Returns: OperationsSummaryResponse with headline and body
    func fetchOperationsSummary(
        scope: SummaryScope,
        fromStation: String? = nil,
        toStation: String? = nil,
        trainId: String? = nil,
        dataSource: String? = nil
    ) async throws -> OperationsSummaryResponse {
        var components = URLComponents(string: "\(baseURL)/v2/routes/summary")!
        var queryItems: [URLQueryItem] = [
            URLQueryItem(name: "scope", value: scope.rawValue)
        ]

        if let fromStation = fromStation {
            queryItems.append(URLQueryItem(name: "from_station", value: fromStation))
        }

        if let toStation = toStation {
            queryItems.append(URLQueryItem(name: "to_station", value: toStation))
        }

        if let trainId = trainId {
            queryItems.append(URLQueryItem(name: "train_id", value: trainId))
        }

        if let dataSource = dataSource {
            queryItems.append(URLQueryItem(name: "data_source", value: dataSource))
        }

        components.queryItems = queryItems

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        print("📊 Fetching operations summary from: \(url)")

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)
            try self.validate(urlResponse)

            do {
                let response = try self.decoder.decode(OperationsSummaryResponse.self, from: data)
                print("✅ Operations summary decoded: \(response.headline)")
                return response
            } catch {
                print("🔴 DECODING ERROR (fetchOperationsSummary): \(error)")
                if let jsonString = String(data: data, encoding: .utf8) {
                    print("🔴 RAW DATA: \(jsonString.prefix(500))")
                }
                throw APIError.decodingError
            }
        }
    }

    // MARK: - V2 API Adapters
    
    private func adaptV2DepartureToTrainV2(_ departure: V2TrainDeparture) -> TrainV2 {
        return TrainV2(
            trainId: departure.trainId,
            journeyDate: departure.journeyDate,
            line: LineInfo(
                code: departure.line.code,
                name: departure.line.name,
                color: departure.line.color
            ),
            destination: departure.destination,
            departure: StationTiming(
                code: departure.departure.code,
                name: departure.departure.name,
                scheduledTime: departure.departure.scheduledTime,
                updatedTime: departure.departure.updatedTime,
                actualTime: departure.departure.actualTime,
                track: departure.departure.track
            ),
            arrival: departure.arrival.map { arrival in
                StationTiming(
                    code: arrival.code,
                    name: arrival.name,
                    scheduledTime: arrival.scheduledTime,
                    updatedTime: arrival.updatedTime,
                    actualTime: arrival.actualTime,
                    track: arrival.track
                )
            },
            trainPosition: TrainPosition(
                lastDepartedStationCode: departure.trainPosition.lastDepartedStationCode,
                atStationCode: departure.trainPosition.atStationCode,
                nextStationCode: departure.trainPosition.nextStationCode
            ),
            dataFreshness: DataFreshness(
                lastUpdated: departure.dataFreshness.lastUpdated,
                ageSeconds: departure.dataFreshness.ageSeconds,
                updateCount: departure.dataFreshness.updateCount,
                collectionMethod: departure.dataFreshness.collectionMethod
            ),
            observationType: departure.observationType,
            isCancelled: departure.isCancelled,
            cancellationReason: departure.cancellationReason,
            isCompleted: false, // Departures are never completed at search time
            dataSource: departure.dataSource,
            stops: nil,
            carCount: departure.carCount,
            crowding: departure.crowding
        )
    }

    private func adaptV2TripOption(_ option: V2TripOption) -> TripOption {
        let legs = option.legs.map { leg in
            TripLeg(
                trainId: leg.trainId,
                journeyDate: leg.journeyDate,
                line: LineInfo(
                    code: leg.line.code,
                    name: leg.line.name,
                    color: leg.line.color
                ),
                dataSource: leg.dataSource,
                destination: leg.destination,
                boarding: StationTiming(
                    code: leg.boarding.code,
                    name: leg.boarding.name,
                    scheduledTime: leg.boarding.scheduledTime,
                    updatedTime: leg.boarding.updatedTime,
                    actualTime: leg.boarding.actualTime,
                    track: leg.boarding.track
                ),
                alighting: StationTiming(
                    code: leg.alighting.code,
                    name: leg.alighting.name,
                    scheduledTime: leg.alighting.scheduledTime,
                    updatedTime: leg.alighting.updatedTime,
                    actualTime: leg.alighting.actualTime,
                    track: leg.alighting.track
                ),
                observationType: leg.observationType,
                isCancelled: leg.isCancelled,
                trainPosition: leg.trainPosition.map {
                    TrainPosition(
                        lastDepartedStationCode: $0.lastDepartedStationCode,
                        atStationCode: $0.atStationCode,
                        nextStationCode: $0.nextStationCode
                    )
                },
                carCount: leg.carCount,
                crowding: leg.crowding
            )
        }

        let transfers = option.transfers.map { transfer in
            TransferInfo(
                fromStation: SimpleStation(code: transfer.fromStation.code, name: transfer.fromStation.name),
                toStation: SimpleStation(code: transfer.toStation.code, name: transfer.toStation.name),
                walkMinutes: transfer.walkMinutes,
                sameStation: transfer.sameStation
            )
        }

        return TripOption(
            legs: legs,
            transfers: transfers,
            departureTime: option.departureTime,
            arrivalTime: option.arrivalTime,
            totalDurationMinutes: option.totalDurationMinutes,
            isDirect: option.isDirect
        )
    }

    private func adaptV2TrainDetailsToTrainV2(_ details: V2TrainDetails, fromStationCode: String?, trackPrediction: V2TrackPrediction? = nil) -> TrainV2 {
        // Find departure and arrival stations from stops
        let departureStop = details.stops.first
        let arrivalStop = details.stops.last
        
        // Convert stops
        let stops = details.stops.map { stop in
            StopV2(
                stationCode: stop.station.code,
                stationName: stop.station.name,
                sequence: stop.stopSequence,
                scheduledArrival: stop.scheduledArrival,
                scheduledDeparture: stop.scheduledDeparture,
                updatedArrival: stop.updatedArrival,
                updatedDeparture: stop.updatedDeparture,
                actualArrival: stop.actualArrival,
                actualDeparture: stop.actualDeparture,
                track: stop.track,
                rawStatus: RawStopStatus(
                    amtrakStatus: stop.rawStatus.amtrakStatus, 
                    njtDepartedFlag: stop.rawStatus.njtDepartedFlag
                ),
                hasDepartedStation: stop.hasDepartedStation,
                predictedArrival: stop.predictedArrival,
                predictedArrivalSamples: stop.predictedArrivalSamples
            )
        }
        
        // Create departure timing from first stop or requested station.
        // Use StopV2.liveEstimatedDeparture (max(updated_*) when both present)
        // to survive NJT's TIME/DEP_TIME inversion at intermediate stops, in
        // case a future endpoint stops normalizing on the server side.
        //
        // The requested stop can *be* the train's terminal — a rider whose own
        // origin is where the train terminates, the #1773 shape — and there
        // the max() would take NJT's turnaround departure. TrainV2 is not built
        // yet, so ask the same predicate it uses (issue #1799). This value
        // becomes TrainV2.departureTime, which getDepartureTime returns
        // directly for the origin station without consulting any stop.
        let njtTerminalIndex = TrainV2.njtTerminalStopIndex(
            dataSource: details.dataSource,
            stops: stops,
            destinationStationCode: arrivalStop?.station.code
        )
        func isTerminal(_ stop: V2StopDetails) -> Bool {
            guard let index = njtTerminalIndex else { return false }
            return stops[index].stationCode == stop.station.code
                && stops[index].sequence == stop.stopSequence
        }

        let departureTiming: StationTiming
        if let fromCode = fromStationCode,
           let requestedStop = details.stops.first(where: { Stations.areEquivalentStations($0.station.code, fromCode) }) {
            departureTiming = StationTiming(
                code: fromCode,
                name: Stations.stationName(forCode: fromCode) ?? requestedStop.station.name,
                scheduledTime: requestedStop.scheduledDeparture,
                updatedTime: StopV2.liveEstimatedDeparture(
                    updatedDeparture: requestedStop.updatedDeparture,
                    updatedArrival: requestedStop.updatedArrival,
                    isNJTTerminal: isTerminal(requestedStop)
                ),
                actualTime: requestedStop.actualDeparture,
                track: requestedStop.track
            )
        } else if let firstStop = departureStop {
            departureTiming = StationTiming(
                code: firstStop.station.code,
                name: firstStop.station.name,
                scheduledTime: firstStop.scheduledDeparture,
                updatedTime: StopV2.liveEstimatedDeparture(
                    updatedDeparture: firstStop.updatedDeparture,
                    updatedArrival: firstStop.updatedArrival,
                    isNJTTerminal: isTerminal(firstStop)
                ),
                actualTime: firstStop.actualDeparture,
                track: firstStop.track
            )
        } else {
            departureTiming = StationTiming(
                code: details.route.originCode,
                name: details.route.origin,
                scheduledTime: nil,
                updatedTime: nil,
                actualTime: nil,
                track: nil
            )
        }
        
        // Create arrival timing from last stop
        let arrivalTiming = arrivalStop.map { stop in
            StationTiming(
                code: stop.station.code,
                name: stop.station.name,
                scheduledTime: stop.scheduledArrival,
                updatedTime: stop.updatedArrival,
                actualTime: stop.actualArrival,
                track: stop.track
            )
        }
        
        return TrainV2(
            trainId: details.trainId,
            journeyDate: details.journeyDate,
            line: LineInfo(
                code: details.line.code,
                name: details.line.name,
                color: details.line.color
            ),
            destination: details.route.destination,
            departure: departureTiming,
            arrival: arrivalTiming,
            trainPosition: TrainPosition(
                lastDepartedStationCode: details.trainPosition.lastDepartedStationCode,
                atStationCode: details.trainPosition.atStationCode,
                nextStationCode: details.trainPosition.nextStationCode
            ),
            dataFreshness: DataFreshness(
                lastUpdated: details.dataFreshness.lastUpdated,
                ageSeconds: details.dataFreshness.ageSeconds,
                updateCount: details.dataFreshness.updateCount,
                collectionMethod: details.dataFreshness.collectionMethod
            ),
            observationType: details.observationType,
            isCancelled: details.isCancelled,
            cancellationReason: details.cancellationReason,
            isCompleted: details.isCompleted,
            dataSource: details.dataSource,
            stops: stops,
            trackPrediction: trackPrediction,
            carCount: details.carCount,
            crowding: details.crowding
        )
    }

    // MARK: - Platform Predictions
    
    func getPlatformPrediction(
        stationCode: String,
        trainId: String,
        journeyDate: Date
    ) async throws -> PlatformPrediction {
        var components = URLComponents(string: "\(baseURL)/v2/predictions/track")!

        let dateFormatter = DateFormatter()
        dateFormatter.dateFormat = "yyyy-MM-dd"
        dateFormatter.timeZone = TimeZone(identifier: "America/New_York")
        let dateString = dateFormatter.string(from: journeyDate)

        components.queryItems = [
            URLQueryItem(name: "station_code", value: stationCode),
            URLQueryItem(name: "train_id", value: trainId),
            URLQueryItem(name: "journey_date", value: dateString)
        ]

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        print("🌐 [APIService] Fetching predictions from: \(url.absoluteString)")

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)

            if let httpResponse = urlResponse as? HTTPURLResponse {
                print("📡 [APIService] Response status: \(httpResponse.statusCode)")
            }
            try self.validate(urlResponse)

            do {
                let prediction = try self.decoder.decode(PlatformPrediction.self, from: data)
                print("✅ [APIService] Successfully decoded platform prediction")
                return prediction
            } catch {
                print("❌ [APIService] Decoding error: \(error)")
                if let responseStr = String(data: data, encoding: .utf8) {
                    print("   Raw response: \(responseStr.prefix(500))...")
                }
                throw APIError.decodingError
            }
        }
    }

    // MARK: - Delay Forecasts

    /// Get delay and cancellation forecast for a train
    func getDelayForecast(
        trainId: String,
        stationCode: String,
        journeyDate: Date
    ) async throws -> DelayForecastResponse {
        var components = URLComponents(string: "\(baseURL)/v2/predictions/delay")!

        let dateFormatter = DateFormatter()
        dateFormatter.dateFormat = "yyyy-MM-dd"
        dateFormatter.timeZone = TimeZone(identifier: "America/New_York")
        let dateString = dateFormatter.string(from: journeyDate)

        components.queryItems = [
            URLQueryItem(name: "train_id", value: trainId),
            URLQueryItem(name: "station_code", value: stationCode),
            URLQueryItem(name: "journey_date", value: dateString)
        ]

        guard let url = components.url else {
            throw APIError.invalidURL
        }

        print("🌐 [APIService] Fetching delay forecast from: \(url.absoluteString)")

        return try await executeWithRetry {
            let (data, urlResponse) = try await self.session.data(from: url)

            if let httpResponse = urlResponse as? HTTPURLResponse {
                print("📡 [APIService] Response status: \(httpResponse.statusCode)")
            }
            try self.validate(urlResponse)

            do {
                let forecast = try self.decoder.decode(DelayForecastResponse.self, from: data)
                print("✅ [APIService] Successfully decoded delay forecast")
                return forecast
            } catch {
                print("❌ [APIService] Decoding error: \(error)")
                if let responseStr = String(data: data, encoding: .utf8) {
                    print("   Raw response: \(responseStr.prefix(500))...")
                }
                throw APIError.decodingError
            }
        }
    }

    // MARK: - User Feedback

    /// Submit user feedback about data issues
    func submitFeedback(
        message: String,
        screen: String,
        trainId: String? = nil,
        originCode: String? = nil,
        destinationCode: String? = nil
    ) async throws {
        let endpoint = "/v2/feedback"
        guard let url = URL(string: "\(baseURL)\(endpoint)") else {
            throw APIError.invalidURL
        }

        struct FeedbackRequest: Encodable {
            let message: String
            let screen: String
            let train_id: String?
            let origin_code: String?
            let destination_code: String?
            let app_version: String?
            let device_model: String?
        }

        let appVersion = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String
        var deviceModel = "Unknown"
        var systemInfo = utsname()
        uname(&systemInfo)
        deviceModel = withUnsafePointer(to: &systemInfo.machine) {
            $0.withMemoryRebound(to: CChar.self, capacity: 1) {
                String(validatingUTF8: $0) ?? "Unknown"
            }
        }

        let body = FeedbackRequest(
            message: message,
            screen: screen,
            train_id: trainId,
            origin_code: originCode,
            destination_code: destinationCode,
            app_version: appVersion,
            device_model: deviceModel
        )

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)

        let (_, response) = try await session.data(for: request)
        try validate(response)

        print("✅ Feedback submitted successfully")
    }

    /// Reports the shape of a finished onboarding so the setup funnel can be
    /// measured. Deliberately carries no station codes — only whether each step
    /// was completed. Best effort: telemetry must never break setup, so failures
    /// are logged and swallowed.
    func reportOnboardingCompleted(
        systems: String,
        homeStationSet: Bool,
        workStationSet: Bool,
        favoritesCount: Int,
        usedLocation: Bool,
        skipped: Bool
    ) async {
        let endpoint = "/v2/telemetry/onboarding"
        guard let url = URL(string: "\(baseURL)\(endpoint)") else { return }

        struct OnboardingCompletedRequest: Encodable {
            let systems: String
            let home_station_set: Bool
            let work_station_set: Bool
            let favorites_count: Int
            let used_location: Bool
            let skipped: Bool
            let app_version: String?
        }

        let body = OnboardingCompletedRequest(
            systems: systems,
            home_station_set: homeStationSet,
            work_station_set: workStationSet,
            favorites_count: favoritesCount,
            used_location: usedLocation,
            skipped: skipped,
            app_version: Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String
        )

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")

        do {
            request.httpBody = try JSONEncoder().encode(body)
            let (_, response) = try await session.data(for: request)
            try validate(response)
        } catch {
            Log.warning("Onboarding telemetry failed: \(error.localizedDescription)")
        }
    }
}

// MARK: - API Errors
enum APIError: LocalizedError {
    case invalidURL
    case noData
    case decodingError
    case invalidParameters
    case encodingError
    case serverError
    case notFound

    var errorDescription: String? {
        switch self {
        case .invalidURL: return "Invalid URL"
        case .noData: return "No data received"
        case .decodingError: return "Failed to decode response"
        case .invalidParameters: return "Invalid parameters provided"
        case .encodingError: return "Failed to encode request body"
        case .serverError: return "Server error"
        case .notFound: return "Resource not found"
        }
    }
}

// MARK: - Route Preference Models

struct RoutePreferenceResponse: Codable {
    let fromStationCode: String
    let toStationCode: String
    let enabledSystems: [String: [String]]

    enum CodingKeys: String, CodingKey {
        case fromStationCode = "from_station_code"
        case toStationCode = "to_station_code"
        case enabledSystems = "enabled_systems"
    }
}

// MARK: - Platform Prediction Models

/// Response from the ML platform prediction API
struct PlatformPrediction: Codable {
    let platformProbabilities: [String: Double]
    let primaryPrediction: String
    let confidence: Double
    let top3: [String]
    let modelVersion: String
    let stationCode: String
    let trainId: String
    // featuresUsed field removed - no longer needed after migration to historical predictor

    enum CodingKeys: String, CodingKey {
        case platformProbabilities = "platform_probabilities"
        case primaryPrediction = "primary_prediction"
        case confidence
        case top3 = "top_3"
        case modelVersion = "model_version"
        case stationCode = "station_code"
        case trainId = "train_id"
        // featuresUsed removed from CodingKeys after historical predictor migration
    }
}

// PredictionFeatures struct removed - obsolete after migration from ML to historical predictor

// MARK: - Platform to Track Mapping

extension PlatformPrediction {
    /// Convert platform probabilities to individual track probabilities
    /// For NY Penn: platforms like "1 & 2" are split into individual tracks
    /// For other stations: track = platform, so return as-is
    func convertToTrackProbabilities() -> [String: Double] {
        // Only NY Penn has platform groupings (multiple tracks per platform)
        // For all other stations, platform = track, so return as-is
        guard stationCode == "NY" else {
            return platformProbabilities
        }

        var trackProbabilities: [String: Double] = [:]

        // Platform to tracks mapping for NY Penn Station
        let platformToTracks: [String: [String]] = [
            "1 & 2": ["1", "2"],
            "3 & 4": ["3", "4"],
            "5 & 6": ["5", "6"],
            "7 & 8": ["7", "8"],
            "9 & 10": ["9", "10"],
            "11 & 12": ["11", "12"],
            "13 & 14": ["13", "14"],
            "15 & 16": ["15", "16"],
            "17": ["17"],
            "18 & 19": ["18", "19"],
            "20 & 21": ["20", "21"]
        ]

        // Convert platform probabilities to track probabilities
        for (platform, probability) in platformProbabilities {
            if let tracks = platformToTracks[platform] {
                // Split probability evenly among tracks in the platform
                let probabilityPerTrack = probability / Double(tracks.count)

                for track in tracks {
                    trackProbabilities[track] = probabilityPerTrack
                }
            }
        }

        return trackProbabilities
    }
}

// MARK: - Route Alert Subscriptions

extension APIService {
    struct DeviceRegisterResponse: Decodable {
        let status: String
    }

    func registerDevice(deviceId: String, apnsToken: String) async throws -> DeviceRegisterResponse {
        let endpoint = "/v2/devices/register"
        guard let url = URL(string: "\(baseURL)\(endpoint)") else {
            throw APIError.invalidURL
        }

        struct RegisterRequest: Encodable {
            let device_id: String
            let apns_token: String
        }

        let body = RegisterRequest(device_id: deviceId, apns_token: apnsToken)

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)

        let (data, response) = try await session.data(for: request)
        try validate(response)
        do {
            return try JSONDecoder().decode(DeviceRegisterResponse.self, from: data)
        } catch {
            throw APIError.decodingError
        }
    }

    func syncAlertSubscriptions(deviceId: String, subscriptions: [RouteAlertSubscription]) async throws {
        let endpoint = "/v2/alerts/subscriptions"
        guard let url = URL(string: "\(baseURL)\(endpoint)") else {
            throw APIError.invalidURL
        }

        struct SubscriptionItem: Encodable {
            let data_source: String
            let line_id: String?
            let from_station_code: String?
            let to_station_code: String?
            let train_id: String?
            let direction: String?
            let active_days: Int
            let active_start_minutes: Int?
            let active_end_minutes: Int?
            let timezone: String?
            let delay_threshold_minutes: Int?
            let service_threshold_pct: Int?
            let cancellation_threshold_pct: Int?
            let notify_cancellation: Bool
            let notify_delay: Bool
            let notify_recovery: Bool
            let digest_time_minutes: Int?
            let include_planned_work: Bool
        }

        struct SyncRequest: Encodable {
            let device_id: String
            let subscriptions: [SubscriptionItem]
        }

        let items = subscriptions.map { sub in
            SubscriptionItem(
                data_source: sub.dataSource,
                line_id: sub.lineId,
                from_station_code: sub.fromStationCode,
                to_station_code: sub.toStationCode,
                train_id: sub.trainId,
                direction: sub.direction,
                active_days: sub.activeDays,
                active_start_minutes: sub.activeStartMinutes,
                active_end_minutes: sub.activeEndMinutes,
                timezone: sub.timezone,
                delay_threshold_minutes: sub.delayThresholdMinutes,
                service_threshold_pct: sub.serviceThresholdPct,
                cancellation_threshold_pct: sub.cancellationThresholdPct,
                notify_cancellation: sub.notifyCancellation,
                notify_delay: sub.notifyDelay,
                notify_recovery: sub.notifyRecovery,
                digest_time_minutes: sub.digestTimeMinutes,
                include_planned_work: sub.includePlannedWork
            )
        }

        let body = SyncRequest(device_id: deviceId, subscriptions: items)

        var request = URLRequest(url: url)
        request.httpMethod = "PUT"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)

        let (_, response) = try await session.data(for: request)
        try validate(response)
    }

}
