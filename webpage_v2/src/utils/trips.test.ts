import { describe, it, expect } from 'vitest';
import { tripLegToTrain } from './trips';
import type { TripOption } from '../types';

const boarding = { code: 'GCT', name: 'Grand Central', scheduled_time: '2026-12-04T17:29:00-05:00' };
const alighting = { code: 'MKAT', name: 'Katonah', scheduled_time: '2026-12-04T18:34:00-05:00' };

function directTrip(leg: Partial<TripOption['legs'][number]> = {}): TripOption {
  return {
    legs: [
      {
        train_id: 'M282868',
        journey_date: '2026-12-04T00:00:00',
        line: { code: 'MNR-HARLEM', name: 'Harlem', color: '#0039A6' },
        data_source: 'MNR',
        destination: 'Southeast',
        boarding,
        alighting,
        observation_type: 'OBSERVED',
        is_cancelled: false,
        ...leg,
      },
    ],
    transfers: [],
    departure_time: boarding.scheduled_time,
    arrival_time: alighting.scheduled_time,
    total_duration_minutes: 65,
    is_direct: true,
  };
}

describe('tripLegToTrain', () => {
  it('maps the leg onto the departure-list train', () => {
    const train = tripLegToTrain(directTrip());
    expect(train.train_id).toBe('M282868');
    expect(train.departure).toEqual(boarding);
    expect(train.arrival).toEqual(alighting);
  });

  it('carries car count and crowding', () => {
    const crowding = {
      level: 'MANY_SEATS' as const,
      quieter_section: null,
      source: 'forecast' as const,
      observed_at: null,
      summary: 'Expected: plenty of seats',
    };
    const train = tripLegToTrain(directTrip({ car_count: 8, crowding }));
    expect(train.car_count).toBe(8);
    expect(train.crowding).toEqual(crowding);
  });
});
