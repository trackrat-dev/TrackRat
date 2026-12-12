import Foundation
import SwiftUI

// MARK: - V2 API Response Models
// These models match the backend_v2 API response structure

// MARK: - Common Models

struct V2LineInfo: Codable {
    let code: String
    let name: String
    let color: String
}

struct V2StationInfo: Codable {
    let code: String
    let name: String
    let scheduledTime: Date?
    let updatedTime: Date?
    let actualTime: Date?
    let track: String?
    
    enum CodingKeys: String, CodingKey {
        case code, name, track
        case scheduledTime = "scheduled_time"
        case updatedTime = "updated_time"
        case actualTime = "actual_time"
    }
}

struct V2DataFreshness: Codable {
    let lastUpdated: Date
    let ageSeconds: Int
    let updateCount: Int?
    let collectionMethod: String?
    
    enum CodingKeys: String, CodingKey {
        case lastUpdated = "last_updated"
        case ageSeconds = "age_seconds"
        case updateCount = "update_count"
        case collectionMethod = "collection_method"
    }
}

struct V2JourneyProgress: Codable {
    let stopsCompleted: Int
    let stopsTotal: Int
    let journeyPercent: Double
    let minutesToArrival: Int?
    let lastDeparted: String?
    let nextArrival: String?

    enum CodingKeys: String, CodingKey {
        case stopsCompleted = "stops_completed"
        case stopsTotal = "stops_total"
        case journeyPercent = "journey_percent"
        case minutesToArrival = "minutes_to_arrival"
        case lastDeparted = "last_departed"
        case nextArrival = "next_arrival"
    }
}

// MARK: - Departures Endpoint Models

struct V2TrainPosition: Codable {
    let lastDepartedStationCode: String?
    let atStationCode: String?
    let nextStationCode: String?
    let betweenStations: Bool

    enum CodingKeys: String, CodingKey {
        case lastDepartedStationCode = "last_departed_station_code"
        case atStationCode = "at_station_code"
        case nextStationCode = "next_station_code"
        case betweenStations = "between_stations"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        lastDepartedStationCode = try container.decodeIfPresent(String.self, forKey: .lastDepartedStationCode)
        atStationCode = try container.decodeIfPresent(String.self, forKey: .atStationCode)
        nextStationCode = try container.decodeIfPresent(String.self, forKey: .nextStationCode)
        betweenStations = try container.decodeIfPresent(Bool.self, forKey: .betweenStations) ?? false
    }
}

/// How full a train is (backend services/crowding.py). `summary` is display-ready,
/// e.g. "Few seats left · more room in the back" or "Expected: plenty of seats".
struct V2Crowding: Codable, Equatable {
    let level: String
    let quieterSection: String?
    let source: String
    let observedAt: Date?
    let summary: String

    enum CodingKeys: String, CodingKey {
        case level, source, summary
        case quieterSection = "quieter_section"
        case observedAt = "observed_at"
    }
}

struct V2TrainDeparture: Codable {
    let trainId: String
    let journeyDate: Date?
    let line: V2LineInfo
    let destination: String
    let departure: V2StationInfo
    let arrival: V2StationInfo?
    let trainPosition: V2TrainPosition
    let dataFreshness: V2DataFreshness
    let dataSource: String
    let observationType: String?
    let isCancelled: Bool
    let cancellationReason: String?
    let isExpired: Bool
    let progress: V2JourneyProgress?
    let predictedArrival: Date?
    let carCount: Int?
    let crowding: V2Crowding?

    enum CodingKeys: String, CodingKey {
        case trainId = "train_id"
        case journeyDate = "journey_date"
        case line, destination, departure, arrival
        case trainPosition = "train_position"
        case dataFreshness = "data_freshness"
        case dataSource = "data_source"
        case observationType = "observation_type"
        case isCancelled = "is_cancelled"
        case cancellationReason = "cancellation_reason"
        case isExpired = "is_expired"
        case progress
        case predictedArrival = "predicted_arrival"
        case carCount = "car_count"
        case crowding
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        trainId = try container.decode(String.self, forKey: .trainId)
        journeyDate = try container.decodeIfPresent(Date.self, forKey: .journeyDate)
        line = try container.decode(V2LineInfo.self, forKey: .line)
        destination = try container.decode(String.self, forKey: .destination)
        departure = try container.decode(V2StationInfo.self, forKey: .departure)
        arrival = try container.decodeIfPresent(V2StationInfo.self, forKey: .arrival)
        trainPosition = try container.decode(V2TrainPosition.self, forKey: .trainPosition)
        dataFreshness = try container.decode(V2DataFreshness.self, forKey: .dataFreshness)
        dataSource = try container.decode(String.self, forKey: .dataSource)
        observationType = try container.decodeIfPresent(String.self, forKey: .observationType)
        isCancelled = try container.decodeIfPresent(Bool.self, forKey: .isCancelled) ?? false
        cancellationReason = try container.decodeIfPresent(String.self, forKey: .cancellationReason)
        isExpired = try container.decodeIfPresent(Bool.self, forKey: .isExpired) ?? false
        progress = try container.decodeIfPresent(V2JourneyProgress.self, forKey: .progress)
        predictedArrival = try container.decodeIfPresent(Date.self, forKey: .predictedArrival)
        carCount = try container.decodeIfPresent(Int.self, forKey: .carCount)
        crowding = try container.decodeIfPresent(V2Crowding.self, forKey: .crowding)
    }

    // Helper to check if this is a scheduled (not observed) train
    var isScheduledOnly: Bool {
        return observationType == "SCHEDULED"
    }
}

struct V2DeparturesResponse: Codable {
    let departures: [V2TrainDeparture]
    let hasDirectRoute: Bool
    let metadata: V2DeparturesMetadata?

    enum CodingKeys: String, CodingKey {
        case departures
        case hasDirectRoute = "has_direct_route"
        case metadata
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        departures = try container.decode([V2TrainDeparture].self, forKey: .departures)
        hasDirectRoute = try container.decodeIfPresent(Bool.self, forKey: .hasDirectRoute) ?? true
        metadata = try container.decodeIfPresent(V2DeparturesMetadata.self, forKey: .metadata)
    }
}

struct V2DeparturesMetadata: Codable {
    // Since backend returns dict[str, Any], we'll decode specific fields we need
    let fromStation: V2StationMetadata?
    let toStation: V2StationMetadata?
    let count: Int?
    let generatedAt: Date?
    
    enum CodingKeys: String, CodingKey {
        case fromStation = "from_station"
        case toStation = "to_station"
        case count
        case generatedAt = "generated_at"
    }
}

struct V2StationMetadata: Codable {
    let code: String
    let name: String
}

// MARK: - Trip Search Endpoint Models

struct V2TripLeg: Codable {
    let trainId: String
    let journeyDate: Date?
    let line: V2LineInfo
    let dataSource: String
    let destination: String
    let boarding: V2StationInfo
    let alighting: V2StationInfo
    let observationType: String?
    let isCancelled: Bool
    let trainPosition: V2TrainPosition?
    let carCount: Int?
    let crowding: V2Crowding?

    enum CodingKeys: String, CodingKey {
        case trainId = "train_id"
        case journeyDate = "journey_date"
        case line, destination, boarding, alighting
        case dataSource = "data_source"
        case observationType = "observation_type"
        case isCancelled = "is_cancelled"
        case trainPosition = "train_position"
        case carCount = "car_count"
        case crowding
    }
}

struct V2TransferInfo: Codable {
    let fromStation: V2SimpleStationInfo
    let toStation: V2SimpleStationInfo
    let walkMinutes: Int
    let sameStation: Bool

    enum CodingKeys: String, CodingKey {
        case fromStation = "from_station"
        case toStation = "to_station"
        case walkMinutes = "walk_minutes"
        case sameStation = "same_station"
    }
}

struct V2TripOption: Codable {
    let legs: [V2TripLeg]
    let transfers: [V2TransferInfo]
    let departureTime: Date
    let arrivalTime: Date
    let totalDurationMinutes: Int
    let isDirect: Bool

    enum CodingKeys: String, CodingKey {
        case legs, transfers
        case departureTime = "departure_time"
        case arrivalTime = "arrival_time"
        case totalDurationMinutes = "total_duration_minutes"
        case isDirect = "is_direct"
    }
}

struct V2TripSearchResponse: Codable {
    let trips: [V2TripOption]
    let metadata: V2TripSearchMetadata?
}

struct V2TripSearchMetadata: Codable {
    let fromStation: V2StationMetadata?
    let toStation: V2StationMetadata?
    let count: Int?
    let searchType: String?
    let generatedAt: Date?

    enum CodingKeys: String, CodingKey {
        case fromStation = "from_station"
        case toStation = "to_station"
        case count
        case searchType = "search_type"
        case generatedAt = "generated_at"
    }
}

// MARK: - Train Details Endpoint Models

struct V2RouteInfo: Codable {
    let origin: String
    let destination: String
    let originCode: String
    let destinationCode: String
    
    enum CodingKeys: String, CodingKey {
        case origin, destination
        case originCode = "origin_code"
        case destinationCode = "destination_code"
    }
}

struct V2RawStopStatus: Codable {
    let amtrakStatus: String?
    let njtDepartedFlag: String?
    
    enum CodingKeys: String, CodingKey {
        case amtrakStatus = "amtrak_status"
        case njtDepartedFlag = "njt_departed_flag"
    }
}

struct V2StopDetails: Codable {
    let station: V2SimpleStationInfo
    let stopSequence: Int
    let scheduledArrival: Date?
    let scheduledDeparture: Date?
    let updatedArrival: Date?
    let updatedDeparture: Date?
    let actualArrival: Date?
    let actualDeparture: Date?
    let track: String?
    let trackAssignedAt: Date?
    let rawStatus: V2RawStopStatus
    let hasDepartedStation: Bool
    let predictedArrival: Date?
    let predictedArrivalSamples: Int?
    
    enum CodingKeys: String, CodingKey {
        case station, track
        case stopSequence = "stop_sequence"
        case scheduledArrival = "scheduled_arrival"
        case scheduledDeparture = "scheduled_departure"
        case updatedArrival = "updated_arrival"
        case updatedDeparture = "updated_departure"
        case actualArrival = "actual_arrival"
        case actualDeparture = "actual_departure"
        case trackAssignedAt = "track_assigned_at"
        case rawStatus = "raw_status"
        case hasDepartedStation = "has_departed_station"
        case predictedArrival = "predicted_arrival"
        case predictedArrivalSamples = "predicted_arrival_samples"
    }
}

struct V2SimpleStationInfo: Codable {
    let code: String
    let name: String
}

struct V2TrainDetails: Codable {
    let trainId: String
    let journeyDate: Date
    let line: V2LineInfo
    let route: V2RouteInfo
    let trainPosition: V2TrainPosition
    let stops: [V2StopDetails]
    let dataFreshness: V2DataFreshness
    let dataSource: String
    let observationType: String?
    let rawTrainState: String?
    let isCancelled: Bool
    let cancellationReason: String?
    let isCompleted: Bool
    let carCount: Int?
    let crowding: V2Crowding?

    enum CodingKeys: String, CodingKey {
        case trainId = "train_id"
        case journeyDate = "journey_date"
        case line, route
        case trainPosition = "train_position"
        case stops
        case dataFreshness = "data_freshness"
        case dataSource = "data_source"
        case observationType = "observation_type"
        case rawTrainState = "raw_train_state"
        case isCancelled = "is_cancelled"
        case cancellationReason = "cancellation_reason"
        case isCompleted = "is_completed"
        case carCount = "car_count"
        case crowding
    }
    
    // Helper to check if this is a scheduled (not observed) train
    var isScheduledOnly: Bool {
        return observationType == "SCHEDULED"
    }
}

struct V2TrackPrediction: Codable {
    let platformProbabilities: [String: Double]
    let primaryPrediction: String
    let confidence: Double
    let top3: [String]
    let stationCode: String

    enum CodingKeys: String, CodingKey {
        case platformProbabilities = "platform_probabilities"
        case primaryPrediction = "primary_prediction"
        case confidence
        case top3 = "top_3"
        case stationCode = "station_code"
    }
}

struct V2TrainDetailsResponse: Codable {
    let train: V2TrainDetails
    let trackPrediction: V2TrackPrediction?

    enum CodingKeys: String, CodingKey {
        case train
        case trackPrediction = "track_prediction"
    }
}

// MARK: - Occupied Tracks Endpoint Models

struct V2OccupiedTracksResponse: Codable {
    let stationCode: String
    let stationName: String
    let occupiedTracks: [String]
    let lastUpdated: Date
    let cacheExpiresAt: Date
    
    enum CodingKeys: String, CodingKey {
        case stationCode = "station_code"
        case stationName = "station_name"
        case occupiedTracks = "occupied_tracks"
        case lastUpdated = "last_updated"
        case cacheExpiresAt = "cache_expires_at"
    }
}

// MARK: - Congestion Data Models

struct TrainLocationData: Codable, Identifiable {
    let trainId: String
    let line: String
    let dataSource: String
    
    // GPS coordinates (Amtrak only)
    let lat: Double?
    let lon: Double?
    
    // Station-based position (NJT and fallback for Amtrak)
    let lastDepartedStation: String?
    let atStation: String?
    let nextStation: String?
    let betweenStations: Bool
    
    // Progress tracking
    let journeyPercent: Double?
    
    // Movement data (Amtrak only)
    let velocity: Double?
    let heading: String?
    
    var id: String { trainId }
    
    enum CodingKeys: String, CodingKey {
        case trainId = "train_id"
        case line
        case dataSource = "data_source"
        case lat
        case lon
        case lastDepartedStation = "last_departed_station"
        case atStation = "at_station"
        case nextStation = "next_station"
        case betweenStations = "between_stations"
        case journeyPercent = "journey_percent"
        case velocity
        case heading
    }
}

struct IndividualJourneySegment: Codable, Identifiable {
    let journeyId: String
    let trainId: String
    let fromStation: String
    let toStation: String
    let fromStationName: String
    let toStationName: String
    let dataSource: String
    let scheduledDeparture: Date
    let actualDeparture: Date
    let scheduledArrival: Date
    let actualArrival: Date
    let scheduledMinutes: Double
    let actualMinutes: Double
    let delayMinutes: Double
    let congestionFactor: Double
    let congestionLevel: String
    let isCancelled: Bool
    let journeyDate: String  // Changed from Date to String since backend sends "YYYY-MM-DD" format
    
    enum CodingKeys: String, CodingKey {
        case journeyId = "journey_id"
        case trainId = "train_id"
        case fromStation = "from_station"
        case toStation = "to_station"
        case fromStationName = "from_station_name"
        case toStationName = "to_station_name"
        case dataSource = "data_source"
        case scheduledDeparture = "scheduled_departure"
        case actualDeparture = "actual_departure"
        case scheduledArrival = "scheduled_arrival"
        case actualArrival = "actual_arrival"
        case scheduledMinutes = "scheduled_minutes"
        case actualMinutes = "actual_minutes"
        case delayMinutes = "delay_minutes"
        case congestionFactor = "congestion_factor"
        case congestionLevel = "congestion_level"
        case isCancelled = "is_cancelled"
        case journeyDate = "journey_date"
    }
    
    // Identifiable
    var id: String {
        "\(journeyId)-\(fromStation)-\(toStation)"
    }
}

struct CongestionMapResponse: Codable {
    let individualSegments: [IndividualJourneySegment]
    let aggregatedSegments: [CongestionSegment]
    let trainPositions: [TrainLocationData]
    let generatedAt: Date
    let timeWindowHours: Int
    let maxPerSegment: Int
    
    // Use a custom metadata structure that matches what backend actually sends
    private let rawMetadata: [String: CodableValue]
    
    enum CodingKeys: String, CodingKey {
        case individualSegments = "individual_segments"
        case aggregatedSegments = "aggregated_segments"
        case trainPositions = "train_positions"
        case generatedAt = "generated_at"
        case timeWindowHours = "time_window_hours"
        case maxPerSegment = "max_per_segment"
        case rawMetadata = "metadata"
    }
    
    // Computed properties to access metadata fields safely
    var totalIndividualSegments: Int {
        rawMetadata["total_individual_segments"]?.intValue ?? 0
    }
    
    var totalAggregatedSegments: Int {
        rawMetadata["total_aggregated_segments"]?.intValue ?? 0
    }
    
    var totalTrains: Int {
        rawMetadata["total_trains"]?.intValue ?? 0
    }
}

// Helper enum to handle different value types in metadata
enum CodableValue: Codable {
    case int(Int)
    case string(String)
    case double(Double)
    case bool(Bool)
    case array([CodableValue])
    case dictionary([String: CodableValue])
    case null

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()

        if container.decodeNil() {
            self = .null
        } else if let intValue = try? container.decode(Int.self) {
            self = .int(intValue)
        } else if let stringValue = try? container.decode(String.self) {
            self = .string(stringValue)
        } else if let doubleValue = try? container.decode(Double.self) {
            self = .double(doubleValue)
        } else if let boolValue = try? container.decode(Bool.self) {
            self = .bool(boolValue)
        } else if let arrayValue = try? container.decode([CodableValue].self) {
            self = .array(arrayValue)
        } else if let dictValue = try? container.decode([String: CodableValue].self) {
            self = .dictionary(dictValue)
        } else {
            throw DecodingError.typeMismatch(CodableValue.self, DecodingError.Context(codingPath: decoder.codingPath, debugDescription: "Unsupported type"))
        }
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .int(let value):
            try container.encode(value)
        case .string(let value):
            try container.encode(value)
        case .double(let value):
            try container.encode(value)
        case .bool(let value):
            try container.encode(value)
        case .array(let value):
            try container.encode(value)
        case .dictionary(let value):
            try container.encode(value)
        case .null:
            try container.encodeNil()
        }
    }

    var intValue: Int? {
        if case .int(let value) = self {
            return value
        }
        return nil
    }

    var stringValue: String? {
        if case .string(let value) = self {
            return value
        }
        return nil
    }
}

struct CongestionSegment: Codable, Identifiable {
    let fromStation: String
    let toStation: String
    let fromStationName: String
    let toStationName: String
    let dataSource: String
    let congestionFactor: Double
    let congestionLevel: String
    let averageDelayMinutes: Double
    let baselineMinutes: Double
    let currentAverageMinutes: Double
    let sampleCount: Int
    let cancellationCount: Int
    let cancellationRate: Double
    // What produced congestionLevel: "delays", "cancellations", or "both"
    // (issue #1638). A segment escalated purely by cancellations must not be
    // captioned as delayed — its trains ran on time, they just did not all run —
    // while a "both" segment must keep both facts. nil for older backends.
    let congestionCause: String?
    // Frequency/health metrics (nil for schedule-only sources like PATCO)
    let trainCount: Int?
    let baselineTrainCount: Double?
    let frequencyFactor: Double?
    let frequencyLevel: String?
    // The real, served station pair this segment was derived from. Skip-stop
    // expansion produces canonical sub-segments whose endpoints no train stops
    // at (e.g. Amtrak CWH→PHN); tapping resolves to this pair so the departures
    // board is populated instead of empty (issue #1560). nil for older backends.
    let realFromStation: String?
    let realToStation: String?

    enum CodingKeys: String, CodingKey {
        case fromStation = "from_station"
        case toStation = "to_station"
        case fromStationName = "from_station_name"
        case toStationName = "to_station_name"
        case dataSource = "data_source"
        case congestionFactor = "congestion_factor"
        case congestionLevel = "congestion_level"
        case averageDelayMinutes = "average_delay_minutes"
        case baselineMinutes = "baseline_minutes"
        case currentAverageMinutes = "current_average_minutes"
        case sampleCount = "sample_count"
        case cancellationCount = "cancellation_count"
        case cancellationRate = "cancellation_rate"
        case congestionCause = "congestion_cause"
        case trainCount = "train_count"
        case baselineTrainCount = "baseline_train_count"
        case frequencyFactor = "frequency_factor"
        case frequencyLevel = "frequency_level"
        case realFromStation = "real_from_station"
        case realToStation = "real_to_station"
    }

    // Identifiable
    var id: String {
        "\(fromStation)-\(toStation)-\(dataSource)"
    }

    /// Station codes to navigate to when this segment is tapped. Resolves a
    /// skip-stop canonical sub-segment (e.g. Amtrak CWH→PHN) to the real served
    /// leg it was derived from, falling back to the segment's own endpoints when
    /// the backend didn't supply a real pair (issue #1560).
    var navFromStation: String { realFromStation ?? fromStation }
    var navToStation: String { realToStation ?? toStation }
    
    /// Scheduled journeys this segment's cancellation rate was measured over.
    /// The rate is cancelled / (running + cancelled), so this is its denominator.
    var totalJourneys: Int { sampleCount + cancellationCount }

    /// What produced this segment's level. Defaults to `.delays` for backends
    /// that predate the field (issue #1638).
    enum Cause: String {
        case delays
        case cancellations
        case both
    }

    var cause: Cause {
        congestionCause.flatMap(Cause.init(rawValue:)) ?? .delays
    }

    /// True when this segment's level owes anything to cancellations — including
    /// the mixed case, whose cancellation count must still be surfaced.
    var involvesCancellations: Bool { cause != .delays }

    // Computed properties for display
    var displayCongestionLevel: String {
        // Keep the tier adjective — it is what the color shows — but name the
        // real cause. Reporting "Severe delays" on a segment whose trains all
        // ran on time is what issue #1638 reported; reporting "Severe
        // cancellations" on one that is also genuinely delayed would contradict
        // the delay shown beside it.
        let tier: String
        switch congestionLevel {
        case "normal": return "Normal conditions"
        case "moderate": tier = "Moderate"
        case "heavy": tier = "Heavy"
        case "severe": tier = "Severe"
        default: return congestionLevel.capitalized
        }
        switch cause {
        case .delays: return "\(tier) delays"
        case .cancellations: return "\(tier) cancellations"
        case .both: return "\(tier) delays and cancellations"
        }
    }

    /// Tier color as a `UIColor`. MapKit renderers use this directly rather than
    /// unwrapping `displayColor`: round-tripping a dynamic system color through
    /// SwiftUI's `Color` and back flattens its light/dark adaptation.
    var displayUIColor: UIColor {
        CongestionColors.color(
            forCongestionFactor: congestionFactor,
            cancellationRate: cancellationRate,
            totalJourneys: totalJourneys)
    }

    var displayColor: Color {
        Color(displayUIColor)
    }

    /// Stable key for the delay color this segment renders as, used to merge
    /// adjacent same-color segments into one map overlay.
    var congestionColorKey: String {
        CongestionColors.congestionColorKey(
            forFactor: congestionFactor,
            cancellationRate: cancellationRate,
            totalJourneys: totalJourneys)
    }

    // MARK: - Frequency/Health Display Properties

    /// Whether this segment has frequency data (real-time sources only)
    var hasFrequencyData: Bool {
        frequencyFactor != nil && baselineTrainCount != nil
    }

    /// Color for frequency/health visualization (higher is better)
    var frequencyDisplayColor: Color {
        guard let factor = frequencyFactor else { return .gray }
        if factor >= 0.9 {
            return .green    // Healthy: ≥90% of baseline
        } else if factor >= 0.7 {
            return .yellow   // Moderate: 70-90% of baseline
        } else if factor >= 0.5 {
            return .orange   // Reduced: 50-70% of baseline
        } else {
            return .red      // Severe: <50% of baseline
        }
    }

    /// Display text for frequency level
    var displayFrequencyLevel: String {
        guard let level = frequencyLevel else { return "No data" }
        switch level {
        case "healthy": return "Healthy service"
        case "moderate": return "Moderate service"
        case "reduced": return "Reduced service"
        case "severe": return "Severe disruption"
        default: return level.capitalized
        }
    }

    /// Percentage of baseline service running
    var frequencyPercentage: Int? {
        guard let factor = frequencyFactor else { return nil }
        return Int((factor * 100).rounded())
    }

    /// Current average minutes between departures
    func currentHeadwayMinutes(timeWindowHours: Int) -> Double? {
        guard let count = trainCount, count > 0 else { return nil }
        return Double(timeWindowHours * 60) / Double(count)
    }

    /// Baseline average minutes between departures
    func baselineHeadwayMinutes(timeWindowHours: Int) -> Double? {
        guard let baseline = baselineTrainCount, baseline > 0 else { return nil }
        return Double(timeWindowHours * 60) / baseline
    }

    /// Human-readable headway string, e.g. "Every ~8 min"
    func headwayDisplayText(timeWindowHours: Int) -> String? {
        guard let headway = currentHeadwayMinutes(timeWindowHours: timeWindowHours) else {
            return nil
        }
        let rounded = Int(headway.rounded())
        if rounded <= 1 {
            return "Every ~1 min"
        }
        return "Every ~\(rounded) min"
    }

    /// Preferred highlight mode based on this segment's data source.
    /// Rapid transit (PATH, Subway, PATCO) → frequency coloring.
    /// Commuter/intercity rail (NJT, Amtrak, LIRR, MNR) → delay coloring.
    var preferredHighlightMode: SegmentHighlightMode {
        guard let system = TrainSystem(rawValue: dataSource) else { return .delays }
        return system.preferredHighlightMode
    }
}

// MARK: - Segment Highlight Mode

/// Display mode for map segment highlighting
enum SegmentHighlightMode: String, CaseIterable {
    case off = "off"
    case health = "health"        // Train frequency vs baseline
    case delays = "delays"        // Congestion/transit time

    var displayName: String {
        switch self {
        case .off: return "Off"
        case .health: return "Train Count"
        case .delays: return "Travel Time"
        }
    }

    var icon: String {
        switch self {
        case .off: return "eye.slash"
        case .health: return "waveform"
        case .delays: return "clock.badge.exclamationmark"
        }
    }

    /// Toggle segments on/off. Per-segment coloring is automatic based on data source.
    var next: SegmentHighlightMode {
        switch self {
        case .off: return .delays
        case .delays, .health: return .off
        }
    }
}

struct StationCoordinates: Codable {
    let lat: Double
    let lon: Double
}

// Removed CongestionMetadata and CongestionLevelCounts structs
// Backend sends metadata as generic dictionary, handled by CodableValue in CongestionMapResponse

// MARK: - Extensions for Display

extension IndividualJourneySegment {
    var displayColor: Color {
        Color(CongestionColors.color(forCongestionFactor: congestionFactor))
    }
    
    /// Convert the journey date string to a Date object
    var journeyDateAsDate: Date? {
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd"
        formatter.timeZone = TimeZone(identifier: "America/New_York")
        return formatter.date(from: journeyDate)
    }
    
    var displayCongestionLevel: String {
        switch congestionLevel {
        case "normal": return "Normal"
        case "moderate": return "Moderate"
        case "heavy": return "Heavy"
        case "severe": return "Severe"
        default: return congestionLevel.capitalized
        }
    }
    
    var delayText: String {
        if delayMinutes > 0 {
            return "+\(Int(delayMinutes))m"
        } else if delayMinutes < 0 {
            return "\(Int(delayMinutes))m"
        } else {
            return "On time"
        }
    }
    
    var trainDisplayName: String {
        // For trains with synthetic IDs (GTFS-derived), show destination instead
        if TrainSystem.syntheticTrainIdSources.contains(dataSource) {
            return toStationName.isEmpty ? Stations.displayName(for: toStation) : toStationName
        }
        return "Train \(trainId)"
    }
}

extension CongestionSegment {
    var fromStationDisplayName: String {
        fromStationName.isEmpty ? Stations.displayName(for: fromStation) : fromStationName
    }

    var toStationDisplayName: String {
        toStationName.isEmpty ? Stations.displayName(for: toStation) : toStationName
    }

    var averageTransitTimeText: String {
        return ""
    }

    var sampleCountText: String {
        "\(sampleCount) train\(sampleCount == 1 ? "" : "s")"
    }

    var delayText: String {
        return ""
    }

    var congestionFactorDisplay: String {
        let percentage = Int((congestionFactor - 1) * 100)
        if percentage > 0 {
            return "+\(percentage)% slower"
        } else {
            return "Normal time"
        }
    }
}

// MARK: - Operations Summary Models

/// Summary scope for operations summary API
enum SummaryScope: String, Codable {
    case network
    case route
    case train
}

/// Delay category for train visualization
enum DelayCategory: String, Codable {
    case onTime = "on_time"
    case slightDelay = "slight_delay"
    case delayed = "delayed"
    case cancelled = "cancelled"
    case unknown

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        let rawValue = try container.decode(String.self)
        self = DelayCategory(rawValue: rawValue) ?? .unknown
    }
}

/// Summary of a single train's delay for visualization
struct TrainDelaySummary: Codable, Identifiable {
    let trainId: String
    let delayMinutes: Double
    let category: DelayCategory
    let scheduledDeparture: Date

    var id: String { trainId }

    enum CodingKeys: String, CodingKey {
        case trainId = "train_id"
        case delayMinutes = "delay_minutes"
        case category
        case scheduledDeparture = "scheduled_departure"
    }
}

/// Raw metrics included with summary response
struct SummaryMetrics: Codable {
    // Departure stats
    let onTimePercentage: Double?
    let averageDelayMinutes: Double?
    // Arrival stats (nil if no arrival data available)
    let arrivalOnTimePercentage: Double?
    let arrivalAverageDelayMinutes: Double?
    // Counts
    let cancellationCount: Int?
    let trainCount: Int?
    let trainsByCategory: [String: [TrainDelaySummary]]?
    let trainsByHeadway: [String: [TrainDelaySummary]]?

    enum CodingKeys: String, CodingKey {
        case onTimePercentage = "on_time_percentage"
        case averageDelayMinutes = "average_delay_minutes"
        case arrivalOnTimePercentage = "arrival_on_time_percentage"
        case arrivalAverageDelayMinutes = "arrival_average_delay_minutes"
        case cancellationCount = "cancellation_count"
        case trainCount = "train_count"
        case trainsByCategory = "trains_by_category"
        case trainsByHeadway = "trains_by_headway"
    }
}

/// Response for operations summary endpoint
struct OperationsSummaryResponse: Codable {
    /// Short headline for collapsed view (max 50 chars)
    let headline: String

    /// Detailed summary (2-4 sentences) for expanded view
    let body: String

    /// Summary scope: network, route, or train
    let scope: String

    /// Time window in minutes (90 for recent, 43200 for 30-day)
    let timeWindowMinutes: Int

    /// Age of data in seconds
    let dataFreshnessSeconds: Int

    /// When summary was generated
    let generatedAt: Date

    /// Raw metrics for optional UI display
    let metrics: SummaryMetrics?

    enum CodingKeys: String, CodingKey {
        case headline
        case body
        case scope
        case timeWindowMinutes = "time_window_minutes"
        case dataFreshnessSeconds = "data_freshness_seconds"
        case generatedAt = "generated_at"
        case metrics
    }

    /// Formatted data freshness for display
    var dataFreshnessFormatted: String {
        if dataFreshnessSeconds < 60 {
            return "just now"
        } else if dataFreshnessSeconds < 3600 {
            let minutes = dataFreshnessSeconds / 60
            return "\(minutes) min ago"
        } else {
            let hours = dataFreshnessSeconds / 3600
            return "\(hours) hr ago"
        }
    }
}

// MARK: - Service Alert Models

struct V2ServiceAlertActivePeriod: Codable {
    let start: Int?
    let end: Int?
}

struct V2ServiceAlert: Codable, Identifiable {
    let alertId: String
    let dataSource: String
    let alertType: String
    let affectedRouteIds: [String]
    let headerText: String
    let descriptionText: String?
    let activePeriods: [V2ServiceAlertActivePeriod]

    var id: String { alertId }

    enum CodingKeys: String, CodingKey {
        case alertId = "alert_id"
        case dataSource = "data_source"
        case alertType = "alert_type"
        case affectedRouteIds = "affected_route_ids"
        case headerText = "header_text"
        case descriptionText = "description_text"
        case activePeriods = "active_periods"
    }

    /// Human-readable alert type label
    var alertTypeLabel: String {
        switch alertType {
        case "planned_work": return "Planned Work"
        case "alert": return "Alert"
        case "elevator": return "Elevator"
        default: return alertType.capitalized
        }
    }

    /// Whether any active period covers the current time
    var isActiveNow: Bool {
        guard !activePeriods.isEmpty else { return true } // No periods = always active
        let now = Date().timeIntervalSince1970
        return activePeriods.contains { period in
            let start = period.start.map { TimeInterval($0) } ?? 0
            let end = period.end.map { TimeInterval($0) } ?? .infinity
            return now >= start && now <= end
        }
    }

    /// Formatted string for the most relevant active period
    var activePeriodText: String? {
        guard !activePeriods.isEmpty else { return nil }

        let now = Date()
        let nowEpoch = now.timeIntervalSince1970

        // Find the current or next-upcoming period
        let sorted = activePeriods.sorted { ($0.start ?? 0) < ($1.start ?? 0) }
        let relevant = sorted.first { period in
            let end = period.end.map { TimeInterval($0) } ?? .infinity
            return end >= nowEpoch
        } ?? sorted.last!

        return Self.formatPeriod(relevant, relativeTo: now)
    }

    /// Additional period count beyond the displayed one
    var additionalPeriodCount: Int {
        max(0, activePeriods.count - 1)
    }

    /// Earliest start time across all active periods (for chronological sorting)
    var earliestStartEpoch: TimeInterval {
        activePeriods.compactMap { $0.start }.map { TimeInterval($0) }.min() ?? 0
    }

    private static func formatPeriod(_ period: V2ServiceAlertActivePeriod, relativeTo now: Date) -> String {
        let calendar = Calendar.current
        let startDate = period.start.map { Date(timeIntervalSince1970: TimeInterval($0)) }
        let endDate = period.end.map { Date(timeIntervalSince1970: TimeInterval($0)) }

        let timeFormatter = DateFormatter()
        timeFormatter.dateFormat = "h:mm a"
        timeFormatter.timeZone = TimeZone(identifier: "America/New_York")

        let dateTimeFormatter = DateFormatter()
        dateTimeFormatter.dateFormat = "MMM d, h:mm a"
        dateTimeFormatter.timeZone = TimeZone(identifier: "America/New_York")

        let dateOnlyFormatter = DateFormatter()
        dateOnlyFormatter.dateFormat = "MMM d"
        dateOnlyFormatter.timeZone = TimeZone(identifier: "America/New_York")

        switch (startDate, endDate) {
        case let (.some(start), .some(end)):
            let tz = TimeZone(identifier: "America/New_York")!
            let sameDay = calendar.isDate(start, inSameDayAs: end)
            // Check if times are midnight (all-day events)
            let startComps = calendar.dateComponents(in: tz, from: start)
            let endComps = calendar.dateComponents(in: tz, from: end)
            let startIsMidnight = startComps.hour == 0 && startComps.minute == 0
            let endIsMidnight = endComps.hour == 0 && endComps.minute == 0

            if startIsMidnight && endIsMidnight {
                // All-day: "Mar 14" or "Mar 14–16"
                if sameDay || calendar.isDate(end, inSameDayAs: calendar.date(byAdding: .day, value: 1, to: start)!) {
                    return dateOnlyFormatter.string(from: start)
                } else {
                    // End midnight means "through" the previous day
                    let adjustedEnd = calendar.date(byAdding: .day, value: -1, to: end) ?? end
                    if calendar.component(.month, from: start) == calendar.component(.month, from: adjustedEnd) {
                        return "\(dateOnlyFormatter.string(from: start))–\(calendar.component(.day, from: adjustedEnd))"
                    }
                    return "\(dateOnlyFormatter.string(from: start)) – \(dateOnlyFormatter.string(from: adjustedEnd))"
                }
            } else if sameDay {
                // Same day with times: "Mar 14, 10:00 PM – 5:00 AM"
                return "\(dateOnlyFormatter.string(from: start)), \(timeFormatter.string(from: start)) – \(timeFormatter.string(from: end))"
            } else {
                // Multi-day with times: "Mar 14, 10:00 PM – Mar 16, 5:00 AM"
                return "\(dateTimeFormatter.string(from: start)) – \(dateTimeFormatter.string(from: end))"
            }
        case let (.some(start), .none):
            return "Starting \(dateTimeFormatter.string(from: start))"
        case let (.none, .some(end)):
            return "Until \(dateTimeFormatter.string(from: end))"
        case (.none, .none):
            return "Ongoing"
        }
    }
}

struct V2ServiceAlertsResponse: Codable {
    let alerts: [V2ServiceAlert]
    let count: Int
}

// MARK: - Delay Forecast Models

/// Delay probability breakdown
struct DelayBreakdownProbabilities: Codable {
    let onTime: Double
    let slight: Double
    let significant: Double
    let major: Double

    enum CodingKeys: String, CodingKey {
        case onTime = "on_time"
        case slight
        case significant
        case major
    }
}

/// Response for delay/cancellation forecast endpoint
struct DelayForecastResponse: Codable {
    let trainId: String
    let stationCode: String
    let journeyDate: String

    /// Probability of cancellation (0.0-1.0)
    let cancellationProbability: Double

    /// Delay probabilities (sum to 1.0 for non-cancelled scenario)
    let delayProbabilities: DelayBreakdownProbabilities

    /// Expected delay in minutes
    let expectedDelayMinutes: Int

    /// Confidence level: "high", "medium", or "low"
    let confidence: String

    /// Historical samples used
    let sampleCount: Int

    /// Factors used in forecast
    let factors: [String]

    enum CodingKeys: String, CodingKey {
        case trainId = "train_id"
        case stationCode = "station_code"
        case journeyDate = "journey_date"
        case cancellationProbability = "cancellation_probability"
        case delayProbabilities = "delay_probabilities"
        case expectedDelayMinutes = "expected_delay_minutes"
        case confidence
        case sampleCount = "sample_count"
        case factors
    }

    // MARK: - Display Helpers

    /// Formatted on-time probability as percentage
    var onTimePercentage: Int {
        Int(delayProbabilities.onTime * 100)
    }

    /// Formatted cancellation probability as percentage
    var cancellationPercentage: Int {
        Int(cancellationProbability * 100)
    }

    /// Whether to show cancellation warning (> 5%)
    var showCancellationWarning: Bool {
        cancellationProbability > 0.05
    }

    /// Color for on-time probability
    var onTimeColor: Color {
        if delayProbabilities.onTime >= 0.80 {
            return .green
        } else if delayProbabilities.onTime >= 0.60 {
            return .yellow
        } else {
            return .orange
        }
    }

    /// Display text for delay breakdown
    var delayBreakdownText: String {
        let onTime = onTimePercentage
        let slight = Int(delayProbabilities.slight * 100)

        if slight > 5 {
            return "\(onTime)% on-time · \(slight)% slight delay"
        } else {
            return "\(onTime)% on-time"
        }
    }

    /// Confidence display text
    var confidenceText: String {
        switch confidence {
        case "high": return "High confidence"
        case "medium": return "Medium confidence"
        default: return "Low confidence"
        }
    }
}
