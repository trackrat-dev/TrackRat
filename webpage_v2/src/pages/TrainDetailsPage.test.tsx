import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import { TrainDetailsPage } from './TrainDetailsPage';
import type { ServiceAlert, TrainDetails } from '../types';

const {
  getTrainDetails,
  getSupportedStations,
  getServiceAlerts,
  getDelayForecast,
  getTrainHistory,
  getTrainSummary,
  getSimilarTrains,
  getPlatformPrediction,
} = vi.hoisted(() => ({
  getTrainDetails: vi.fn(),
  getSupportedStations: vi.fn(),
  getServiceAlerts: vi.fn(),
  getDelayForecast: vi.fn(),
  getTrainHistory: vi.fn(),
  getTrainSummary: vi.fn(),
  getSimilarTrains: vi.fn(),
  getPlatformPrediction: vi.fn(),
}));

vi.mock('../services/api', () => ({
  apiService: {
    getTrainDetails,
    getSupportedStations,
    getServiceAlerts,
    getDelayForecast,
    getTrainHistory,
    getTrainSummary,
    getSimilarTrains,
    getPlatformPrediction,
  },
}));

/**
 * Tests the shouldShowPredictions logic from TrainDetailsPage.
 * The actual condition in the component is:
 *   stationSupported && !predictionStop?.track && !predictionStop?.has_departed_station && !train.is_cancelled
 */
function shouldShowPredictions(
  stationSupported: boolean,
  predictionStop: { track?: string | null; has_departed_station: boolean } | undefined,
  isCancelled: boolean,
): boolean {
  return (
    stationSupported &&
    !predictionStop?.track &&
    !predictionStop?.has_departed_station &&
    !isCancelled
  );
}

describe('shouldShowPredictions', () => {
  it('shows predictions when station is supported, no track assigned, not departed, not cancelled', () => {
    expect(shouldShowPredictions(true, { has_departed_station: false }, false)).toBe(true);
  });

  it('hides predictions when station is not supported', () => {
    expect(shouldShowPredictions(false, { has_departed_station: false }, false)).toBe(false);
  });

  it('hides predictions when track is already assigned', () => {
    expect(shouldShowPredictions(true, { track: '5', has_departed_station: false }, false)).toBe(false);
  });

  it('hides predictions when train has departed the origin station', () => {
    expect(shouldShowPredictions(true, { has_departed_station: true }, false)).toBe(false);
  });

  it('hides predictions when train is cancelled', () => {
    expect(shouldShowPredictions(true, { has_departed_station: false }, true)).toBe(false);
  });

  it('does not crash when predictionStop is undefined (station not found in stops)', () => {
    // When predictionStop is undefined, optional chaining returns undefined,
    // and !undefined is true — so only stationSupported gates visibility.
    // In practice, stationSupported would be false if the station isn't in the stops list.
    expect(shouldShowPredictions(true, undefined, false)).toBe(true);
    expect(shouldShowPredictions(false, undefined, false)).toBe(false);
  });

  it('hides predictions when departed AND track assigned (multiple disqualifiers)', () => {
    expect(shouldShowPredictions(true, { track: '3', has_departed_station: true }, false)).toBe(false);
  });
});

function makeTrain(overrides: Partial<TrainDetails> = {}): TrainDetails {
  return {
    train_id: '412',
    journey_date: '2026-04-01',
    line: { code: 'LIRR-PW', name: 'Port Washington Branch', color: '#C60C30' },
    route: {
      origin: 'Port Washington',
      destination: 'New York Penn Station',
      origin_code: 'PW',
      destination_code: 'NY',
    },
    stops: [
      {
        station: { code: 'PW', name: 'Port Washington' },
        stop_sequence: 1,
        scheduled_departure: '2026-04-01T08:00:00-04:00',
        has_departed_station: false,
      },
      {
        station: { code: 'NY', name: 'New York Penn Station' },
        stop_sequence: 2,
        scheduled_arrival: '2026-04-01T08:40:00-04:00',
        has_departed_station: false,
      },
    ],
    data_freshness: {
      last_updated: '2026-04-01T08:00:00Z',
      age_seconds: 5,
      update_count: 1,
      collection_method: null,
    },
    data_source: 'LIRR',
    observation_type: 'OBSERVED',
    is_cancelled: false,
    is_completed: false,
    ...overrides,
  };
}

function makeAlert(overrides: Partial<ServiceAlert> = {}): ServiceAlert {
  return {
    alert_id: 'alert-1',
    data_source: 'LIRR',
    alert_type: 'alert',
    affected_route_ids: [],
    header_text: 'Service disruption',
    description_text: 'Details.',
    active_periods: [],
    ...overrides,
  };
}

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/train/:trainId/:from?/:to?" element={<TrainDetailsPage />} />
      </Routes>
    </MemoryRouter>
  );
}

function resetApiMocks() {
  localStorage.clear();
  getTrainDetails.mockReset();
  getSupportedStations.mockReset();
  getServiceAlerts.mockReset();
  getDelayForecast.mockReset();
  getTrainHistory.mockReset();
  getTrainSummary.mockReset();
  getSimilarTrains.mockReset();
  getPlatformPrediction.mockReset();

  getSupportedStations.mockResolvedValue({ stations: [] });
  getServiceAlerts.mockResolvedValue({ alerts: [], count: 0 });
  getDelayForecast.mockResolvedValue(null);
  getTrainHistory.mockResolvedValue(null);
  getTrainSummary.mockResolvedValue(null);
  getSimilarTrains.mockResolvedValue(null);
  getPlatformPrediction.mockResolvedValue(null);
}

describe('TrainDetailsPage service alerts', () => {
  beforeEach(resetApiMocks);

  it('shows LIRR alerts with numeric GTFS affected_route_ids for a LIRR-PW train', async () => {
    getTrainDetails.mockResolvedValue({ train: makeTrain() });
    getServiceAlerts.mockResolvedValue({
      alerts: [
        makeAlert({
          alert_id: 'lirr-9',
          data_source: 'LIRR',
          affected_route_ids: ['9'],
          header_text: 'Port Washington Branch delays',
        }),
      ],
      count: 1,
    });

    renderAt('/train/412/PW/NY?date=2026-04-01&data_source=LIRR');

    const toggle = await screen.findByRole('button', {
      name: /show service alerts \(1\): port washington branch delays/i,
    });
    fireEvent.click(toggle);
    expect(await screen.findByText('Port Washington Branch delays')).toBeInTheDocument();
  });

  it('shows MNR alerts with numeric GTFS affected_route_ids for an MNR-HUD train', async () => {
    getTrainDetails.mockResolvedValue({
      train: makeTrain({
        train_id: '718',
        line: { code: 'MNR-HUD', name: 'Hudson Line', color: '#009B3A' },
        data_source: 'MNR',
      }),
    });
    getServiceAlerts.mockResolvedValue({
      alerts: [
        makeAlert({
          alert_id: 'mnr-1',
          data_source: 'MNR',
          affected_route_ids: ['1'],
          header_text: 'Hudson Line signal delays',
        }),
      ],
      count: 1,
    });

    renderAt('/train/718?date=2026-04-01&data_source=MNR');

    const toggle = await screen.findByRole('button', {
      name: /show service alerts \(1\): hudson line signal delays/i,
    });
    fireEvent.click(toggle);
    expect(await screen.findByText('Hudson Line signal delays')).toBeInTheDocument();
  });

  it('keeps NJT alerts scoped to the train line', async () => {
    getTrainDetails.mockResolvedValue({
      train: makeTrain({
        train_id: '3515',
        line: { code: 'NE', name: 'Northeast Corridor', color: '#EE3A43' },
        data_source: 'NJT',
      }),
    });
    getServiceAlerts.mockResolvedValue({
      alerts: [
        makeAlert({
          alert_id: 'njt-ne',
          data_source: 'NJT',
          affected_route_ids: ['NE'],
          header_text: 'Northeast Corridor delays',
        }),
        makeAlert({
          alert_id: 'njt-nc',
          data_source: 'NJT',
          affected_route_ids: ['NC'],
          header_text: 'North Jersey Coast Line delays',
        }),
      ],
      count: 2,
    });

    renderAt('/train/3515?date=2026-04-01&data_source=NJT');

    const toggle = await screen.findByRole('button', {
      name: /show service alerts \(1\): northeast corridor delays/i,
    });
    fireEvent.click(toggle);
    expect(await screen.findByText('Northeast Corridor delays')).toBeInTheDocument();
    expect(screen.queryByText('North Jersey Coast Line delays')).not.toBeInTheDocument();
  });
});

describe('TrainDetailsPage headings and synthetic train IDs', () => {
  beforeEach(resetApiMocks);

  it('shows "Train <id>" and line subtitle for real public train-number systems', async () => {
    getTrainDetails.mockResolvedValue({
      train: makeTrain({
        train_id: '3515',
        data_source: 'NJT',
        line: { code: 'NEC', name: 'Northeast Corridor', color: '#003DA5' },
        route: {
          origin: 'Trenton',
          destination: 'New York Penn Station',
          origin_code: 'TR',
          destination_code: 'NY',
        },
      }),
    });

    renderAt('/train/3515/TR/NY?data_source=NJT');

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'Train 3515' })).toBeInTheDocument();
    });
    expect(screen.getByText('Northeast Corridor')).toBeInTheDocument();
  });

  it('hides raw synthetic trip IDs on Subway and renders line + destination', async () => {
    getTrainDetails.mockResolvedValue({
      train: makeTrain({
        train_id: 'S6X-L0S2-6-1091-S01_055500_6..S02R',
        data_source: 'SUBWAY',
        line: { code: '6X', name: '6 Pelham Express', color: '#00933C' },
        route: {
          origin: 'Pelham Bay Park',
          destination: 'Brooklyn Bridge-City Hall',
          origin_code: '601',
          destination_code: '640',
        },
      }),
    });

    renderAt('/train/S6X-L0S2-6-1091-S01_055500_6..S02R?data_source=SUBWAY');

    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: '6 Pelham Express to Brooklyn Bridge-City Hall' })
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/S6X-L0S2/)).not.toBeInTheDocument();
    expect(screen.queryByText('6 Pelham Express')).not.toBeInTheDocument();
  });

  it('hides raw synthetic trip IDs on SEPTA Metro even when SCHEDULED', async () => {
    getTrainDetails.mockResolvedValue({
      train: makeTrain({
        train_id: '849102',
        data_source: 'SEPTA_METRO',
        observation_type: 'SCHEDULED',
        line: { code: 'SEPTA-B1', name: 'Broad Street Line Local', color: '#F26100' },
        route: {
          origin: 'NRG Station',
          destination: 'Fern Rock',
          origin_code: 'NRG',
          destination_code: 'FRK',
        },
      }),
    });

    renderAt('/train/849102?data_source=SEPTA_METRO');

    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: 'Broad Street Line Local to Fern Rock' })
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/849102/)).not.toBeInTheDocument();
    expect(screen.queryByText('Train TBD')).not.toBeInTheDocument();
  });
});
