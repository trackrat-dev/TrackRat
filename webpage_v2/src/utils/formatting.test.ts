import { describe, it, expect } from 'vitest';
import {
  formatArrivalDelayText,
  formatCrowdingLine,
  formatDelayText,
  formatTrainDisplayTitle,
  getStatusBadgeClass,
  isSyntheticTrainId,
} from './formatting';
import type { Crowding } from '../types';

describe('formatDelayText', () => {
  it('returns "On time" for zero delay', () => {
    expect(formatDelayText(0)).toBe('On time');
  });

  it('returns "On time" for negative delay (early)', () => {
    expect(formatDelayText(-3)).toBe('On time');
  });

  it('returns singular "1 min late" for exactly 1 minute', () => {
    expect(formatDelayText(1)).toBe('1 min late');
  });

  it('returns plural "X mins late" for delays > 1', () => {
    expect(formatDelayText(5)).toBe('5 mins late');
    expect(formatDelayText(30)).toBe('30 mins late');
  });
});

describe('formatArrivalDelayText', () => {
  it('returns singular "Arrives 1 min late" for exactly 1 minute', () => {
    expect(formatArrivalDelayText(1)).toBe('Arrives 1 min late');
  });

  it('returns plural "Arrives X mins late" for delays > 1', () => {
    expect(formatArrivalDelayText(9)).toBe('Arrives 9 mins late');
    expect(formatArrivalDelayText(30)).toBe('Arrives 30 mins late');
  });
});

describe('getStatusBadgeClass', () => {
  it('returns success colors for "on time"', () => {
    const cls = getStatusBadgeClass('on time');
    expect(cls).toContain('bg-success/20');
    expect(cls).toContain('text-success');
  });

  it('returns accent colors for "boarding"', () => {
    const cls = getStatusBadgeClass('boarding');
    expect(cls).toContain('bg-accent/20');
    expect(cls).toContain('text-accent');
  });

  it('returns info colors for "departed"', () => {
    const cls = getStatusBadgeClass('departed');
    expect(cls).toContain('bg-info/15');
    expect(cls).toContain('text-info');
  });

  it('returns warning colors for "delayed"', () => {
    const cls = getStatusBadgeClass('delayed');
    expect(cls).toContain('text-warning');
  });

  it('returns error colors for "cancelled"', () => {
    const cls = getStatusBadgeClass('cancelled');
    expect(cls).toContain('text-error');
  });

  it('returns success colors for "arrived"', () => {
    const cls = getStatusBadgeClass('arrived');
    expect(cls).toContain('text-success');
  });

  it('returns visible muted colors for unknown status (light theme)', () => {
    const cls = getStatusBadgeClass('something-unknown');
    expect(cls).toContain('bg-text-muted/15');
    expect(cls).toContain('text-text-secondary');
    // Should NOT have white text (invisible on light background)
    expect(cls).not.toContain('text-white');
  });

  it('is case-insensitive', () => {
    const cls = getStatusBadgeClass('On Time');
    expect(cls).toContain('text-success');
  });

  it('always includes base classes', () => {
    const cls = getStatusBadgeClass('on time');
    expect(cls).toContain('px-2');
    expect(cls).toContain('py-1');
    expect(cls).toContain('rounded-full');
    expect(cls).toContain('text-xs');
    expect(cls).toContain('font-semibold');
  });
});

describe('formatCrowdingLine', () => {
  const crowding: Crowding = {
    level: 'FEW_SEATS',
    quieter_section: 'rear',
    source: 'live',
    observed_at: '2026-12-04T20:32:03-05:00',
    summary: 'Few seats left · more room in the back',
  };

  it('joins the car count and the summary', () => {
    expect(formatCrowdingLine(10, crowding)).toBe('10 cars · Few seats left · more room in the back');
  });

  it('shows either part alone', () => {
    expect(formatCrowdingLine(8, null)).toBe('8 cars');
    expect(formatCrowdingLine(null, crowding)).toBe('Few seats left · more room in the back');
  });

  it('uses the singular for one car', () => {
    expect(formatCrowdingLine(1, undefined)).toBe('1 car');
  });

  it('returns null when nothing is known', () => {
    expect(formatCrowdingLine(undefined, undefined)).toBeNull();
    expect(formatCrowdingLine(0, null)).toBeNull();
    expect(formatCrowdingLine(-1, null)).toBeNull();
  });
});

describe('isSyntheticTrainId', () => {
  it('returns true for synthetic train-ID sources matching iOS TrainSystem.syntheticTrainIdSources', () => {
    for (const source of [
      'PATH',
      'PATCO',
      'LIRR',
      'MNR',
      'SUBWAY',
      'METRA',
      'WMATA',
      'BART',
      'MBTA',
      'SEPTA_METRO',
    ]) {
      expect(isSyntheticTrainId(source)).toBe(true);
    }
  });

  it('returns false for real public train-number sources and empty values', () => {
    for (const source of ['NJT', 'AMTRAK', 'SEPTA_RR', undefined, null, '']) {
      expect(isSyntheticTrainId(source)).toBe(false);
    }
  });
});

describe('formatTrainDisplayTitle', () => {
  it('shows "Train <id>" for observed real train-number sources', () => {
    expect(
      formatTrainDisplayTitle({
        trainId: '3515',
        dataSource: 'NJT',
        observationType: 'OBSERVED',
        lineName: 'Northeast Corridor',
        destination: 'New York Penn Station',
      })
    ).toBe('Train 3515');
    expect(
      formatTrainDisplayTitle({
        trainId: '512',
        dataSource: 'SEPTA_RR',
        observationType: 'OBSERVED',
        lineName: 'Paoli/Thorndale Line',
        destination: 'Thorndale',
      })
    ).toBe('Train 512');
  });

  it('shows "Train TBD" for scheduled real train-number sources', () => {
    expect(
      formatTrainDisplayTitle({
        trainId: '3515',
        dataSource: 'NJT',
        observationType: 'SCHEDULED',
        lineName: 'Northeast Corridor',
        destination: 'New York Penn Station',
      })
    ).toBe('Train TBD');
  });

  it('shows line and destination instead of opaque IDs for synthetic sources', () => {
    expect(
      formatTrainDisplayTitle({
        trainId: 'S6X-L0S2-6-1091-S01_055500_6..S02R',
        dataSource: 'SUBWAY',
        observationType: 'OBSERVED',
        lineName: '6 Pelham Express',
        destination: 'Brooklyn Bridge-City Hall',
      })
    ).toBe('6 Pelham Express to Brooklyn Bridge-City Hall');

    expect(
      formatTrainDisplayTitle({
        trainId: '849102',
        dataSource: 'SEPTA_METRO',
        observationType: 'SCHEDULED',
        lineName: 'Broad Street Line Local',
        destination: 'Fern Rock',
      })
    ).toBe('Broad Street Line Local to Fern Rock');
  });

  it('falls back cleanly when lineName or destination is missing on synthetic sources', () => {
    expect(
      formatTrainDisplayTitle({
        trainId: 'PATH_123',
        dataSource: 'PATH',
        destination: '33rd Street',
      })
    ).toBe('33rd Street');

    expect(
      formatTrainDisplayTitle({
        trainId: 'PATH_123',
        dataSource: 'PATH',
        lineName: 'Journal Square - 33rd Street',
      })
    ).toBe('Journal Square - 33rd Street');
  });
});
