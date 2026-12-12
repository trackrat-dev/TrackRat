import { TrainDetails, TrainDetailsResponse, PlatformPrediction, OperationsSummaryResponse, TripSearchResponse, SupportedStationsResponse, DelayForecastResponse, FeedbackRequest, ServiceAlertsResponse, TrainHistoryResponse, RouteHistoryResponse, CongestionResponse, DeparturesResponse } from '../types';
import { getTodayDateString } from '../utils/date';

const BASE_URL = import.meta.env.VITE_API_BASE_URL || 'https://apiv2.trackrat.net/api/v2';
const CACHE_DURATION = 120000; // 2 minutes in milliseconds
const REQUEST_TIMEOUT_MS = 15000; // Hard cap so a stalled fetch never blocks polling

interface CacheEntry<T> {
  data: T;
  timestamp: number;
}

export class APIRequestError extends Error {
  status?: number;

  constructor(message: string, status?: number) {
    super(message);
    this.name = 'APIRequestError';
    this.status = status;
  }
}

/** Combine a caller-supplied signal (if any) with a timeout signal. */
function combineSignals(external?: AbortSignal): AbortSignal {
  const timeout = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
  if (!external) return timeout;
  // AbortSignal.any aborts as soon as any input aborts (caller unmount OR timeout)
  return AbortSignal.any([external, timeout]);
}

export class APIService {
  private cache = new Map<string, CacheEntry<unknown>>();

  private async fetch<T>(url: string, useCache = true, signal?: AbortSignal): Promise<T> {
    const cacheKey = url;

    // Check cache
    if (useCache) {
      const cached = this.cache.get(cacheKey);
      if (cached && Date.now() - cached.timestamp < CACHE_DURATION) {
        return cached.data as T;
      }
    }

    try {
      const response = await fetch(url, { signal: combineSignals(signal) });

      if (!response.ok) {
        throw new APIRequestError(`Failed to fetch data: ${response.status} ${response.statusText}`, response.status);
      }

      const data = await response.json();

      // Cache the result
      if (useCache) {
        this.cache.set(cacheKey, {
          data,
          timestamp: Date.now(),
        });
      }

      return data as T;
    } catch (error) {
      // Drop any stale cache entry so a subsequent retry actually hits the network
      // rather than continuing to serve a now-suspect cached response.
      this.cache.delete(cacheKey);

      // Preserve AbortError so callers (e.g. polling hooks) can distinguish
      // intentional cancellation from real failures.
      if (error instanceof DOMException && error.name === 'AbortError') {
        throw error;
      }
      // AbortSignal.timeout fires a TimeoutError DOMException — surface it as a
      // user-facing failure, but with a clearer message.
      if (error instanceof DOMException && error.name === 'TimeoutError') {
        throw new APIRequestError('Request timed out');
      }
      if (error instanceof APIRequestError) {
        throw error;
      }
      if (error instanceof Error) {
        throw new APIRequestError(`Failed to fetch data: ${error.message}`);
      }
      throw new APIRequestError('Failed to fetch data: Unknown error');
    }
  }

  /**
   * Error policy for optional endpoints (predictions, summaries, history).
   * These endpoints are not present for every train/station, so a 404 means
   * "not available here" and is reported as an empty result (null). Every other
   * failure — network error, timeout, 5xx — is a genuine problem that the caller
   * must be able to surface (e.g. an inline "couldn't load" note), so it is
   * re-thrown. AbortError is always re-thrown so pollers can ignore cancellation.
   */
  private nullOn404(error: unknown): null {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    if (error instanceof APIRequestError && error.status === 404) return null;
    throw error;
  }

  async getTrainDetails(
    trainId: string,
    date?: string,
    options?: { dataSource?: string; fromStation?: string; signal?: AbortSignal }
  ): Promise<TrainDetailsResponse> {
    const dateParam = date || getTodayDateString();
    const searchParams = new URLSearchParams({ date: dateParam });
    if (options?.dataSource) searchParams.set('data_source', options.dataSource);
    if (options?.fromStation) searchParams.set('from_station', options.fromStation);
    const url = `${BASE_URL}/trains/${encodeURIComponent(trainId)}?${searchParams.toString()}`;
    // Don't cache train details - always fetch fresh
    return this.fetch<TrainDetailsResponse>(url, false, options?.signal);
  }

  async findTrainByNumber(
    trainId: string,
    options?: { date?: string; dataSource?: string; fromStation?: string }
  ): Promise<TrainDetails | null> {
    try {
      const response = await this.getTrainDetails(
        trainId,
        options?.date,
        {
          dataSource: options?.dataSource,
          fromStation: options?.fromStation,
        }
      );
      return response.train;
    } catch (error) {
      if (error instanceof APIRequestError && error.status === 404) {
        return null;
      }
      throw error;
    }
  }

  async searchTrips(from: string, to: string, limit = 50, date?: string, signal?: AbortSignal): Promise<TripSearchResponse> {
    let url = `${BASE_URL}/trips/search?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}&limit=${limit}&hide_departed=true`;
    if (date) url += `&date=${encodeURIComponent(date)}`;
    return this.fetch<TripSearchResponse>(url, false, signal); // Don't cache — 30s polling needs fresh data
  }

  async getDepartures(
    from: string,
    opts?: {
      to?: string;
      limit?: number;
      dataSources?: string;
      /** Scope to specific line codes (line-detail view); filtered server-side before the limit. */
      lines?: string[];
      /** Journey date (YYYY-MM-DD). Omit for today; future dates are served from GTFS. */
      date?: string;
      hideDeparted?: boolean;
      signal?: AbortSignal;
    }
  ): Promise<DeparturesResponse> {
    const params = new URLSearchParams({ from });
    if (opts?.to) params.set('to', opts.to);
    params.set('limit', String(opts?.limit ?? 50));
    if (opts?.dataSources) params.set('data_sources', opts.dataSources);
    if (opts?.lines && opts.lines.length > 0) params.set('lines', opts.lines.join(','));
    if (opts?.date) params.set('date', opts.date);
    if (opts?.hideDeparted) params.set('hide_departed', 'true');
    const url = `${BASE_URL}/trains/departures?${params.toString()}`;
    return this.fetch<DeparturesResponse>(url, false, opts?.signal); // Uncached — the station board polls
  }

  /**
   * Recently-departed trains from a station (last `windowMinutes`, default 120).
   * Mirrors the departures shape but returns trains already gone — used to build
   * the Route Status "did I just miss my train?" timeline. Uncached: 30s polling
   * needs fresh data.
   */
  async getRecentDepartures(
    from: string,
    options: {
      to?: string;
      windowMinutes?: number;
      dataSources?: string;
      lines?: string[];
      limit?: number;
      signal?: AbortSignal;
    } = {}
  ): Promise<DeparturesResponse> {
    const params = new URLSearchParams({ from });
    if (options.to) params.set('to', options.to);
    params.set('window_minutes', String(options.windowMinutes ?? 120));
    if (options.dataSources) params.set('data_sources', options.dataSources);
    // Scope to specific line codes when known (line-detail view) — see
    // getRouteHistory for why shared-terminal lines need this.
    if (options.lines && options.lines.length > 0) params.set('lines', options.lines.join(','));
    if (options.limit !== undefined) params.set('limit', options.limit.toString());
    const url = `${BASE_URL}/trains/recent-departures?${params.toString()}`;
    return this.fetch<DeparturesResponse>(url, false, options.signal);
  }

  async getRouteSummary(from: string, to: string, signal?: AbortSignal, lines?: string[]): Promise<OperationsSummaryResponse | null> {
    try {
      const params = new URLSearchParams({ scope: 'route', from_station: from, to_station: to });
      // Scope to specific line codes when known (line-detail view) — see
      // getRouteHistory for why shared-terminal lines need this.
      if (lines && lines.length > 0) params.set('lines', lines.join(','));
      const url = `${BASE_URL}/routes/summary?${params.toString()}`;
      return await this.fetch<OperationsSummaryResponse>(url, true, signal);
    } catch (err) {
      return this.nullOn404(err);
    }
  }

  async getPlatformPrediction(
    stationCode: string,
    trainId: string,
    journeyDate: string,
    signal?: AbortSignal
  ): Promise<PlatformPrediction | null> {
    try {
      const url = `${BASE_URL}/predictions/track?station_code=${stationCode}&train_id=${trainId}&journey_date=${journeyDate}`;
      return await this.fetch<PlatformPrediction>(url, false, signal); // Don't cache predictions
    } catch (err) {
      return this.nullOn404(err);
    }
  }

  async getDelayForecast(
    trainId: string,
    stationCode: string,
    journeyDate: string,
    signal?: AbortSignal
  ): Promise<DelayForecastResponse | null> {
    try {
      const url = `${BASE_URL}/predictions/delay?train_id=${encodeURIComponent(trainId)}&station_code=${encodeURIComponent(stationCode)}&journey_date=${encodeURIComponent(journeyDate)}`;
      return await this.fetch<DelayForecastResponse>(url, false, signal);
    } catch (err) {
      return this.nullOn404(err);
    }
  }

  async getSupportedStations(): Promise<SupportedStationsResponse> {
    const url = `${BASE_URL}/predictions/supported-stations`;
    return this.fetch<SupportedStationsResponse>(url);
  }

  async getTrainHistory(trainId: string, days = 365, fromStation?: string, toStation?: string, signal?: AbortSignal): Promise<TrainHistoryResponse | null> {
    try {
      const params = new URLSearchParams({ days: days.toString() });
      if (fromStation) params.set('from_station', fromStation);
      if (toStation) params.set('to_station', toStation);
      const url = `${BASE_URL}/trains/${encodeURIComponent(trainId)}/history?${params.toString()}`;
      return await this.fetch<TrainHistoryResponse>(url, true, signal);
    } catch (err) {
      return this.nullOn404(err);
    }
  }

  async getTrainSummary(trainId: string, from: string, to: string, signal?: AbortSignal): Promise<OperationsSummaryResponse | null> {
    try {
      const url = `${BASE_URL}/routes/summary?scope=train&train_id=${encodeURIComponent(trainId)}&from_station=${encodeURIComponent(from)}&to_station=${encodeURIComponent(to)}`;
      return await this.fetch<OperationsSummaryResponse>(url, true, signal);
    } catch (err) {
      return this.nullOn404(err);
    }
  }

  async getRouteHistory(from: string, to: string, dataSource: string, days = 30, hours?: number, lines?: string[]): Promise<RouteHistoryResponse | null> {
    try {
      const params = new URLSearchParams({
        from_station: from,
        to_station: to,
        data_source: dataSource,
      });
      if (hours !== undefined) {
        params.set('hours', hours.toString());
      } else {
        params.set('days', days.toString());
      }
      // Scope to specific line codes when known (line-detail view). Lines that
      // share terminal stations (e.g. NJT Main/Bergen HB↔SF, PATH JSQ-33/JSQ-33H)
      // would otherwise return combined history for the same from/to pair.
      if (lines && lines.length > 0) {
        params.set('lines', lines.join(','));
      }
      const url = `${BASE_URL}/routes/history?${params.toString()}`;
      return await this.fetch<RouteHistoryResponse>(url);
    } catch {
      return null;
    }
  }

  async getCongestion(signal?: AbortSignal): Promise<CongestionResponse> {
    const url = `${BASE_URL}/routes/congestion`;
    return this.fetch<CongestionResponse>(url, true, signal);
  }

  async getNetworkSummary(dataSource?: string, signal?: AbortSignal): Promise<OperationsSummaryResponse | null> {
    try {
      const params = new URLSearchParams({ scope: 'network' });
      if (dataSource) params.set('data_source', dataSource);
      const url = `${BASE_URL}/routes/summary?${params.toString()}`;
      return await this.fetch<OperationsSummaryResponse>(url, true, signal);
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') throw err;
      return null;
    }
  }

  async getServiceAlerts(dataSource?: string, alertType?: string, signal?: AbortSignal): Promise<ServiceAlertsResponse> {
    const params = new URLSearchParams();
    if (dataSource) params.set('data_source', dataSource);
    if (alertType) params.set('alert_type', alertType);
    const query = params.toString();
    const url = `${BASE_URL}/alerts/service${query ? `?${query}` : ''}`;
    return this.fetch<ServiceAlertsResponse>(url, true, signal);
  }

  async submitFeedback(feedback: FeedbackRequest): Promise<void> {
    const url = `${BASE_URL}/feedback`;
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(feedback),
    });
    if (!response.ok) {
      throw new Error(`Failed to submit feedback: ${response.status}`);
    }
  }

}

export const apiService = new APIService();
