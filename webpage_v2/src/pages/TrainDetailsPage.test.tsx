import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { TrainDetailsPage } from './TrainDetailsPage';
import type { TrainDetails } from '../types';

vi.mock('../services/api', () => ({
  apiService: {
    getTrainDetails: vi.fn(),
    getSupportedStations: vi.fn().mockResolvedValue({ stations: [] }),
    getServiceAlerts: vi.fn().mockResolvedValue({ alerts: [], count: 0 }),
    getTrainHistory: vi.fn().mockResolvedValue({ trains: [], total_count: 0 }),
    getSimilarTrains: vi.fn().mockResolvedValue({ trains: [], total_count: 0 }),
  },
}));

vi.mock('../components/DelayForecastCard', () => ({ DelayForecastCard: () => null }));
vi.mock('../components/HistoricalPerformance', () => ({ HistoricalPerformance: () => null }));
vi.mock('../components/SimilarTrainsPanel', () => ({ SimilarTrainsPanel: () => null }));

// eslint-disable-next-line import/first
import { apiService } from '../services/api';

function makeTrainDetails(overrides: Partial<TrainDetails> = {}): TrainDetails {
  return {
    train_id: '3515',
    journey_date: '2025-01-15',
    line: { code: 'NEC', name: 'Northeast Corridor', color: '#003DA5' },
    route: {
      origin: 'Trenton',
      destination: 'New York Penn Station',
      origin_code: 'TR',
      destination_code: 'NY',
    },
    stops: [
      {
        station: { code: 'TR', name: 'Trenton' },
        stop_sequence: 1,
        scheduled_departure: '2025-01-15T14:00:00-05:00',
        has_departed_station: false,
      },
      {
        station: { code: 'NY', name: 'New York Penn Station' },
        stop_sequence: 2,
        scheduled_arrival: '2025-01-15T15:10:00-05:00',
        has_departed_station: false,
      },
    ],
    data_freshness: {
      last_updated: '2025-01-15T14:00:00Z',
      age_seconds: 10,
      update_count: 1,
      collection_method: null,
    },
    data_source: 'NJT',
    observation_type: 'OBSERVED',
    is_cancelled: false,
    is_completed: false,
    ...overrides,
  };
}

function renderPage(initialEntry: string) {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/train/:trainId/:from?/:to?" element={<TrainDetailsPage />} />
      </Routes>
    </MemoryRouter>
  );
}

describe('TrainDetailsPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(apiService.getSupportedStations).mockResolvedValue({
      stations: [],
      count: 0,
      min_samples: 10,
      min_confidence: 0.5,
    });
    vi.mocked(apiService.getServiceAlerts).mockResolvedValue({ alerts: [], count: 0 });
  });

  it('shows "Train <id>" and line subtitle for real public train-number systems', async () => {
    vi.mocked(apiService.getTrainDetails).mockResolvedValue({ train: makeTrainDetails() });

    renderPage('/train/3515/TR/NY?data_source=NJT');

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'Train 3515' })).toBeInTheDocument();
    });
    expect(screen.getByText('Northeast Corridor')).toBeInTheDocument();
  });

  it('hides raw synthetic trip IDs on Subway and renders line + destination', async () => {
    vi.mocked(apiService.getTrainDetails).mockResolvedValue({
      train: makeTrainDetails({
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

    renderPage('/train/S6X-L0S2-6-1091-S01_055500_6..S02R?data_source=SUBWAY');

    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: '6 Pelham Express to Brooklyn Bridge-City Hall' })
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/S6X-L0S2/)).not.toBeInTheDocument();
    expect(screen.queryByText('6 Pelham Express')).not.toBeInTheDocument();
  });

  it('hides raw synthetic trip IDs on SEPTA Metro even when SCHEDULED', async () => {
    vi.mocked(apiService.getTrainDetails).mockResolvedValue({
      train: makeTrainDetails({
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

    renderPage('/train/849102?data_source=SEPTA_METRO');

    await waitFor(() => {
      expect(
        screen.getByRole('heading', { name: 'Broad Street Line Local to Fern Rock' })
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/849102/)).not.toBeInTheDocument();
    expect(screen.queryByText('Train TBD')).not.toBeInTheDocument();
  });
});
