import XCTest
@testable import TrackRat

class V2APIModelsTests: XCTestCase {

    // MARK: - DelayCategory Unknown-Case Fallback

    func testTrainDelaySummaryDecodesKnownCategory() throws {
        let json = """
        {
            "train_id": "3847",
            "delay_minutes": 5,
            "category": "slight_delay",
            "scheduled_departure": "2026-03-28T12:00:00-04:00"
        }
        """

        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601

        let summary = try decoder.decode(TrainDelaySummary.self, from: json.data(using: .utf8)!)

        XCTAssertEqual(summary.category, .slightDelay)
    }

    func testTrainDelaySummaryFallsBackToUnknownForUnrecognizedCategory() throws {
        // Backend adds a new delay_category value the app doesn't know about yet.
        // Decode must degrade to .unknown instead of failing the whole response.
        let json = """
        {
            "train_id": "3847",
            "delay_minutes": 5,
            "category": "severely_delayed",
            "scheduled_departure": "2026-03-28T12:00:00-04:00"
        }
        """

        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601

        let summary = try decoder.decode(TrainDelaySummary.self, from: json.data(using: .utf8)!)

        XCTAssertEqual(summary.category, .unknown)
    }

    // MARK: - Crowding

    private func decodeLeg(extraFields: String) throws -> V2TripLeg {
        let json = """
        {
            "train_id": "L1978",
            "line": {"code": "RK", "name": "Ronkonkoma", "color": "#A626AA"},
            "data_source": "LIRR",
            "destination": "Ronkonkoma",
            "boarding": {"code": "NY", "name": "New York Penn Station", "scheduled_time": "2026-12-04T20:21:00-05:00"},
            "alighting": {"code": "RON", "name": "Ronkonkoma", "scheduled_time": "2026-12-04T21:42:00-05:00"},
            "is_cancelled": false\(extraFields)
        }
        """
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return try decoder.decode(V2TripLeg.self, from: json.data(using: .utf8)!)
    }

    func testTripLegDecodesCarCountAndCrowding() throws {
        let leg = try decodeLeg(extraFields: """
        ,
            "car_count": 10,
            "crowding": {
                "level": "MANY_SEATS",
                "quieter_section": "rear",
                "source": "live",
                "observed_at": "2026-12-04T20:32:03-05:00",
                "summary": "Plenty of seats · more room in the back"
            }
        """)

        XCTAssertEqual(leg.carCount, 10)
        XCTAssertEqual(leg.crowding?.level, "MANY_SEATS")
        XCTAssertEqual(leg.crowding?.quieterSection, "rear")
        XCTAssertEqual(leg.crowding?.observedAt, Date(timeIntervalSince1970: 1_796_434_323))
        XCTAssertEqual(leg.crowding?.summary, "Plenty of seats · more room in the back")
    }

    func testTripLegWithoutCrowdingDecodesAsUnknown() throws {
        // Older backends and trains without data send nothing or null.
        let missing = try decodeLeg(extraFields: "")
        XCTAssertNil(missing.carCount)
        XCTAssertNil(missing.crowding)

        let null = try decodeLeg(extraFields: ", \"car_count\": null, \"crowding\": null")
        XCTAssertNil(null.carCount)
        XCTAssertNil(null.crowding)
    }
}
