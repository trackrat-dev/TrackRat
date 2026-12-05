import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { APIRequestError, APIService } from './api';

// Mock global fetch
const mockFetch = vi.fn();
vi.stubGlobal('fetch', mockFetch);

function jsonResponse(data: unknown, status = 200) {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    json: () => Promise.resolve(data),
  });
}

let api: APIService;

beforeEach(() => {
  mockFetch.mockReset();
  api = new APIService(); // Fresh instance with empty cache
});

describe('getTrainDetails', () => {
  it('constructs correct URL with train ID and date', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.getTrainDetails('3515', '2025-01-15');

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('/trains/3515?date=2025-01-15'),
      expect.anything()
    );
  });

  it('includes data source when provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.getTrainDetails('3515', '2025-01-15', { dataSource: 'NJT' });

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('data_source=NJT'),
      expect.anything()
    );
  });

  it('includes from station when provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.getTrainDetails('3515', '2025-01-15', { fromStation: 'TR' });

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('from_station=TR'),
      expect.anything()
    );
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('uses Eastern Time today date when no date provided (even after UTC midnight)', async () => {
    vi.useFakeTimers();
    // 2026-11-29T01:30:00Z is 20:30 EST on 2026-11-28 (UTC is already Nov 29)
    vi.setSystemTime(new Date('2026-11-29T01:30:00Z'));
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.getTrainDetails('3515');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('/trains/3515?date=2026-11-28');
  });

  it('encodes special characters in train ID', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train: {} }));

    await api.getTrainDetails('A/B');

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('/trains/A%2FB'),
      expect.anything()
    );
  });

  it('does not cache (always fetches fresh)', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.getTrainDetails('3515', '2025-01-15');
    await api.getTrainDetails('3515', '2025-01-15');

    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it('throws on HTTP error', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    await expect(api.getTrainDetails('3515')).rejects.toThrow('Failed to fetch data');
  });

  it('throws on network error', async () => {
    mockFetch.mockRejectedValue(new TypeError('Network error'));

    await expect(api.getTrainDetails('3515')).rejects.toThrow('Failed to fetch data');
  });
});

describe('findTrainByNumber', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('uses Eastern Time date when date option is omitted after UTC midnight', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-29T01:30:00Z'));
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.findTrainByNumber('3515', { dataSource: 'NJT' });

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('/trains/3515?date=2026-11-28&data_source=NJT');
  });

  it('returns null on 404 not found', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 404));

    await expect(api.findTrainByNumber('3515')).resolves.toBeNull();
  });

  it('rethrows non-404 failures', async () => {
    mockFetch.mockRejectedValue(new APIRequestError('Failed to fetch data: Network error'));

    await expect(api.findTrainByNumber('3515')).rejects.toThrow('Failed to fetch data');
  });
});

describe('searchTrips', () => {
  it('constructs correct URL with from, to, limit, and hide_departed', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('/trips/search?');
    expect(url).toContain('from=NY');
    expect(url).toContain('to=NP');
    expect(url).toContain('limit=50');
    expect(url).toContain('hide_departed=true');
  });

  it('uses custom limit', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP', 25);

    expect(mockFetch).toHaveBeenCalledWith(expect.stringContaining('limit=25'), expect.anything());
  });

  it('appends date parameter when provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP', 50, '2025-03-28');

    expect(mockFetch).toHaveBeenCalledWith(expect.stringContaining('date=2025-03-28'), expect.anything());
  });

  it('omits date parameter when not provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP');

    expect(mockFetch).toHaveBeenCalledWith(expect.not.stringContaining('date='), expect.anything());
  });

  it('encodes station codes', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('S+1', 'S 2');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('from=S%2B1');
    expect(url).toContain('to=S%202');
  });

  it('does not cache (polled endpoint)', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP');
    await api.searchTrips('NY', 'NP');

    expect(mockFetch).toHaveBeenCalledTimes(2);
  });
});

describe('getRouteSummary', () => {
  it('returns null when the route has no summary (404)', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 404));

    const result = await api.getRouteSummary('NY', 'NP');
    expect(result).toBeNull();
  });

  it('throws on server error so callers can surface it', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    await expect(api.getRouteSummary('NY', 'NP')).rejects.toThrow(APIRequestError);
  });

  it('constructs correct URL with scope=route', async () => {
    mockFetch.mockReturnValue(jsonResponse({ headline: 'test', body: '' }));

    await api.getRouteSummary('NY', 'NP');

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('scope=route&from_station=NY&to_station=NP'),
      expect.anything()
    );
  });
});

describe('getPlatformPrediction', () => {
  it('returns null when predictions are unavailable (404)', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 404));

    const result = await api.getPlatformPrediction('NY', '3515', '2025-01-15');
    expect(result).toBeNull();
  });

  it('throws on server error so callers can surface it', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    await expect(api.getPlatformPrediction('NY', '3515', '2025-01-15')).rejects.toThrow(APIRequestError);
  });

  it('constructs correct URL', async () => {
    mockFetch.mockReturnValue(jsonResponse({ primary_prediction: '7' }));

    await api.getPlatformPrediction('NY', '3515', '2025-01-15');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('station_code=NY');
    expect(url).toContain('train_id=3515');
    expect(url).toContain('journey_date=2025-01-15');
  });
});

describe('getDelayForecast', () => {
  it('returns null when a forecast is unavailable (404)', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 404));

    const result = await api.getDelayForecast('3515', 'NY', '2025-01-15');
    expect(result).toBeNull();
  });

  it('throws on server error so callers can surface it', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    await expect(api.getDelayForecast('3515', 'NY', '2025-01-15')).rejects.toThrow(APIRequestError);
  });

  it('constructs correct URL', async () => {
    mockFetch.mockReturnValue(jsonResponse({ cancellation_probability: 0.1 }));

    await api.getDelayForecast('3515', 'NY', '2025-01-15');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('train_id=3515');
    expect(url).toContain('station_code=NY');
    expect(url).toContain('journey_date=2025-01-15');
  });
});

describe('getTrainHistory', () => {
  it('returns null when no history exists (404)', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 404));

    const result = await api.getTrainHistory('3515');
    expect(result).toBeNull();
  });

  it('throws on server error so callers can surface it', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    await expect(api.getTrainHistory('3515')).rejects.toThrow(APIRequestError);
  });

  it('constructs URL with default days=365', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train_id: '3515', journeys: [] }));

    await api.getTrainHistory('3515');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('/trains/3515/history?');
    expect(url).toContain('days=365');
  });

  it('includes from/to station params when provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train_id: '3515', journeys: [] }));

    await api.getTrainHistory('3515', 30, 'NY', 'NP');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('days=30');
    expect(url).toContain('from_station=NY');
    expect(url).toContain('to_station=NP');
  });

  it('omits from/to when not provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train_id: '9999', journeys: [] }));

    await api.getTrainHistory('9999', 365);

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).not.toContain('from_station');
    expect(url).not.toContain('to_station');
  });
});

describe('getRouteHistory', () => {
  it('returns null on failure (fail-silent)', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    const result = await api.getRouteHistory('NY', 'NP', 'NJT');
    expect(result).toBeNull();
  });

  it('constructs URL with all required params', async () => {
    mockFetch.mockReturnValue(jsonResponse({ route: {}, aggregate_stats: {} }));

    await api.getRouteHistory('NY', 'NP', 'NJT', 90);

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('from_station=NY');
    expect(url).toContain('to_station=NP');
    expect(url).toContain('data_source=NJT');
    expect(url).toContain('days=90');
  });

  it('appends lines filter when line codes are provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ route: {}, aggregate_stats: {} }));

    await api.getRouteHistory('HB', 'SF', 'NJT', 30, undefined, ['MA', 'Ma']);

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('lines=MA%2CMa');
  });

  it('omits lines filter when line codes are absent or empty', async () => {
    mockFetch.mockReturnValue(jsonResponse({ route: {}, aggregate_stats: {} }));

    await api.getRouteHistory('NY', 'NP', 'NJT', 30, undefined, []);

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).not.toContain('lines=');
  });
});

describe('getCongestion', () => {
  it('fetches from correct endpoint', async () => {
    mockFetch.mockReturnValue(jsonResponse({ aggregated_segments: [], generated_at: '' }));

    await api.getCongestion();

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('/routes/congestion'),
      expect.anything()
    );
  });
});

describe('getNetworkSummary', () => {
  it('uses scope=network', async () => {
    mockFetch.mockReturnValue(jsonResponse({ headline: 'test' }));

    await api.getNetworkSummary();

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('scope=network'),
      expect.anything()
    );
  });

  it('includes data_source when a system is passed', async () => {
    mockFetch.mockReturnValue(jsonResponse({ headline: 'test' }));

    await api.getNetworkSummary('NJT');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('scope=network');
    expect(url).toContain('data_source=NJT');
  });

  it('omits data_source when no system is passed', async () => {
    mockFetch.mockReturnValue(jsonResponse({ headline: 'test' }));

    await api.getNetworkSummary();

    expect(mockFetch.mock.calls[0][0]).not.toContain('data_source');
  });

  it('returns null on failure (fail-silent)', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    const result = await api.getNetworkSummary();
    expect(result).toBeNull();
  });
});

describe('getServiceAlerts', () => {
  it('constructs URL with data_source filter', async () => {
    mockFetch.mockReturnValue(jsonResponse({ alerts: [], count: 0 }));

    await api.getServiceAlerts('SUBWAY');

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('data_source=SUBWAY'),
      expect.anything()
    );
  });

  it('constructs URL with both filters', async () => {
    mockFetch.mockReturnValue(jsonResponse({ alerts: [], count: 0 }));

    await api.getServiceAlerts('LIRR', 'alert');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('data_source=LIRR');
    expect(url).toContain('alert_type=alert');
  });

  it('constructs URL without filters when none provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ alerts: [], count: 0 }));

    await api.getServiceAlerts();

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringMatching(/\/alerts\/service$/),
      expect.anything()
    );
  });
});

describe('submitFeedback', () => {
  it('sends POST request with JSON body', async () => {
    mockFetch.mockReturnValue(jsonResponse({ status: 'received' }));

    await api.submitFeedback({
      message: 'Great app!',
      screen: 'web_feedback',
    });

    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining('/feedback'),
      expect.objectContaining({
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: expect.stringContaining('"message":"Great app!"'),
      })
    );
  });

  it('throws on HTTP error', async () => {
    mockFetch.mockReturnValue(jsonResponse(null, 500));

    await expect(
      api.submitFeedback({ message: 'test', screen: 'test' })
    ).rejects.toThrow('Failed to submit feedback: 500');
  });

  it('includes all optional fields in body', async () => {
    mockFetch.mockReturnValue(jsonResponse({ status: 'received' }));

    await api.submitFeedback({
      message: 'Bug report',
      screen: 'train_details',
      train_id: '3515',
      origin_code: 'NY',
      destination_code: 'NP',
      app_version: 'web-1.0.0',
      device_model: 'Chrome',
    });

    const body = JSON.parse(mockFetch.mock.calls[0][1].body);
    expect(body.message).toBe('Bug report');
    expect(body.screen).toBe('train_details');
    expect(body.train_id).toBe('3515');
    expect(body.origin_code).toBe('NY');
    expect(body.destination_code).toBe('NP');
  });
});

describe('caching behavior', () => {
  it('caches cacheable endpoints (getSupportedStations)', async () => {
    mockFetch.mockReturnValue(jsonResponse({ stations: [{ code: 'NY' }], total_predictions_enabled: 1 }));

    const result1 = await api.getSupportedStations();
    const result2 = await api.getSupportedStations();

    expect(mockFetch).toHaveBeenCalledTimes(1);
    expect(result1).toEqual(result2);
  });

  it('caches getServiceAlerts', async () => {
    mockFetch.mockReturnValue(jsonResponse({ alerts: [], count: 0 }));

    await api.getServiceAlerts('SUBWAY');
    await api.getServiceAlerts('SUBWAY');

    expect(mockFetch).toHaveBeenCalledTimes(1);
  });

  it('does not share cache between different URLs', async () => {
    mockFetch.mockReturnValue(jsonResponse({ alerts: [], count: 0 }));

    await api.getServiceAlerts('SUBWAY');
    await api.getServiceAlerts('LIRR');

    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it('does not cache uncacheable endpoints (getTrainDetails)', async () => {
    mockFetch.mockReturnValue(jsonResponse({ train: { train_id: '3515' } }));

    await api.getTrainDetails('3515', '2025-01-15');
    await api.getTrainDetails('3515', '2025-01-15');

    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it('does not cache searchTrips', async () => {
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP');
    await api.searchTrips('NY', 'NP');

    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  it('drops cached entry after a subsequent error so retries hit network', async () => {
    // First call: succeeds and is cached
    mockFetch.mockReturnValueOnce(jsonResponse({ stations: [{ code: 'NY' }], total_predictions_enabled: 1 }));
    await api.getSupportedStations();
    expect(mockFetch).toHaveBeenCalledTimes(1);

    // Manually expire the cached entry by stubbing Date.now ahead of the cache window
    const realNow = Date.now;
    const expired = realNow() + 121_000;
    Date.now = () => expired;
    try {
      // Next call hits network because cache window passed; this fails
      mockFetch.mockReturnValueOnce(jsonResponse(null, 500));
      await expect(api.getSupportedStations()).rejects.toThrow('Failed to fetch data');

      // The error must invalidate the cache; the *next* call must hit network again,
      // not return the original (now-stale) success.
      mockFetch.mockReturnValueOnce(jsonResponse({ stations: [{ code: 'NP' }], total_predictions_enabled: 2 }));
      const result = await api.getSupportedStations();
      expect(mockFetch).toHaveBeenCalledTimes(3);
      expect(result.total_predictions_enabled).toBe(2);
    } finally {
      Date.now = realNow;
    }
  });
});

describe('abort handling', () => {
  it('rethrows AbortError unchanged when caller signal aborts', async () => {
    const controller = new AbortController();
    mockFetch.mockImplementation((_url: string, init?: RequestInit) => {
      return new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          const err = new DOMException('Aborted', 'AbortError');
          reject(err);
        });
      });
    });

    const promise = api.searchTrips('NY', 'NP', 50, undefined, controller.signal);
    controller.abort();

    await expect(promise).rejects.toMatchObject({ name: 'AbortError' });
  });

  it('passes the combined signal to fetch', async () => {
    const controller = new AbortController();
    mockFetch.mockReturnValue(jsonResponse({ trips: [], metadata: {} }));

    await api.searchTrips('NY', 'NP', 50, undefined, controller.signal);

    const init = mockFetch.mock.calls[0][1] as RequestInit;
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });
});

describe('getDepartures', () => {
  it('constructs a station-only departures URL', async () => {
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getDepartures('HB', { limit: 30 });

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('/trains/departures?');
    expect(url).toContain('from=HB');
    expect(url).toContain('limit=30');
    expect(url).not.toContain('to=');
  });

  it('includes an optional destination when provided', async () => {
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getDepartures('HB', { to: 'NY' });

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('from=HB');
    expect(url).toContain('to=NY');
  });

  it('does not cache (polling needs fresh data)', async () => {
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getDepartures('HB');
    await api.getDepartures('HB');

    expect(mockFetch).toHaveBeenCalledTimes(2);
  });

  // These assert the backend's snake_case wire names. Page-level tests mock this
  // module, so they'd pass even if an option never reached the query string or
  // reached it under the wrong name.
  it('sends the line scope, date and hide_departed under their backend names', async () => {
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getDepartures('HB', {
      to: 'SF',
      dataSources: 'NJT',
      lines: ['MA', 'Ma'],
      date: '2999-01-20',
      hideDeparted: true,
    });

    const url = mockFetch.mock.calls[0][0] as string;
    const params = new URLSearchParams(url.split('?')[1]);
    expect(params.get('data_sources')).toBe('NJT');
    expect(params.get('lines')).toBe('MA,Ma');
    expect(params.get('date')).toBe('2999-01-20');
    expect(params.get('hide_departed')).toBe('true');
  });

  it('omits the optional scope params entirely when unset', async () => {
    // An empty `lines=` or a stray `hide_departed=false` would change the
    // backend's behaviour and defeat its response cache key.
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getDepartures('HB', { lines: [], hideDeparted: false });

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).not.toContain('lines=');
    expect(url).not.toContain('date=');
    expect(url).not.toContain('hide_departed=');
  });
});

describe('getRecentDepartures', () => {
  it('constructs a recent-departures URL with the look-back window', async () => {
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getRecentDepartures('HB', { windowMinutes: 120, limit: 10 });

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('/trains/recent-departures?');
    expect(url).toContain('from=HB');
    expect(url).toContain('window_minutes=120');
    expect(url).toContain('limit=10');
  });

  it('defaults the window to 120 minutes', async () => {
    mockFetch.mockReturnValue(jsonResponse({ departures: [], metadata: {} }));

    await api.getRecentDepartures('HB');

    const url = mockFetch.mock.calls[0][0] as string;
    expect(url).toContain('window_minutes=120');
  });
});
