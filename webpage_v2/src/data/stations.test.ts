import { describe, it, expect } from 'vitest';
import {
  STATIONS,
  getStationByCode,
  searchStations,
  searchStationsPartitioned,
  getGroupedPrimaryStations,
  SYSTEM_ORDER,
  PRIMARY_STATIONS,
  AVAILABLE_SYSTEMS,
  DISABLED_SYSTEMS,
  ALERT_CAPABLE_SYSTEMS,
  LINE_SCOPED_ALERT_SYSTEMS,
  SYSTEM_NAMES,
} from './stations';

describe('STATIONS', () => {
  it('contains stations sorted alphabetically by name', () => {
    for (let i = 1; i < STATIONS.length; i++) {
      expect(
        STATIONS[i - 1].name.localeCompare(STATIONS[i].name),
      ).toBeLessThanOrEqual(0);
    }
  });

  it('has no more than 5 duplicate station codes', () => {
    const codes = STATIONS.map(s => s.code);
    const dupes = codes.length - new Set(codes).size;
    expect(dupes).toBeLessThanOrEqual(5);
  });

  it('contains more than 1000 stations', () => {
    expect(STATIONS.length).toBeGreaterThan(1000);
  });
});

describe('getStationByCode', () => {
  it('returns NY Penn Station for code "NY"', () => {
    const station = getStationByCode('NY');
    expect(station).toBeDefined();
    expect(station!.name).toContain('Penn');
    expect(station!.code).toBe('NY');
  });

  it('returns undefined for unknown code', () => {
    expect(getStationByCode('ZZZZZ_NONEXISTENT')).toBeUndefined();
  });

  it('returns first STATIONS entry for duplicate codes (BOS, BBY, PVD)', () => {
    for (const code of ['BOS', 'BBY', 'PVD']) {
      const byMap = getStationByCode(code);
      const byFind = STATIONS.find(s => s.code === code);
      expect(byMap).toBeDefined();
      expect(byFind).toBeDefined();
      expect(byMap!.system).toBe(byFind!.system);
    }
  });

  it('returns correct station for each system', () => {
    const cases: [string, string][] = [
      ['NP', 'NJT'],
      ['PCH', 'PATH'],
      ['MANS', 'MNR'],
      ['JAM', 'LIRR'],
      ['CUS', 'METRA'],
    ];
    for (const [code, expectedSystem] of cases) {
      const station = getStationByCode(code);
      expect(station).toBeDefined();
      expect(station!.system).toBe(expectedSystem);
    }
  });

  it('resolves alias codes (PHO->HB, PNK->NP) to canonical station', () => {
    // PHO (Hoboken PATH) and PNK (Newark PATH) are not in the searchable
    // catalog but still appear in route topology and shareable URLs.
    expect(getStationByCode('PHO')?.code).toBe('HB');
    expect(getStationByCode('PNK')?.code).toBe('NP');
  });
});

describe('searchStations', () => {
  it('returns empty array for empty query', () => {
    expect(searchStations('')).toEqual([]);
    expect(searchStations('   ')).toEqual([]);
  });

  it('finds stations by name substring (case-insensitive)', () => {
    const results = searchStations('penn');
    expect(results.length).toBeGreaterThan(0);
    for (const station of results) {
      const match =
        station.name.toLowerCase().includes('penn') ||
        station.code.toLowerCase().includes('penn');
      expect(match).toBe(true);
    }
  });

  it('finds stations by code', () => {
    const results = searchStations('NY');
    expect(results.length).toBeGreaterThan(0);
    expect(results.some(s => s.code === 'NY')).toBe(true);
  });

  it('limits results to 15 by default', () => {
    const results = searchStations('a');
    expect(results.length).toBeLessThanOrEqual(15);
  });

  it('respects custom limit', () => {
    const results = searchStations('a', undefined, 5);
    expect(results.length).toBeLessThanOrEqual(5);
  });

  it('filters by transit system', () => {
    const results = searchStations('new', ['PATH']);
    for (const station of results) {
      expect(station.system).toBe('PATH');
    }
  });

  it('returns same matches regardless of query case', () => {
    const lower = searchStations('trenton');
    const upper = searchStations('TRENTON');
    const mixed = searchStations('TreNtOn');
    expect(lower.map(s => s.code)).toEqual(upper.map(s => s.code));
    expect(lower.map(s => s.code)).toEqual(mixed.map(s => s.code));
  });

  it('finds stations across multiple systems when no filter', () => {
    const results = searchStations('penn', undefined, 100);
    const systems = new Set(results.map(s => s.system));
    expect(systems.size).toBeGreaterThan(1);
  });
});

describe('searchStationsPartitioned', () => {
  it('returns empty arrays for empty query', () => {
    const { matched, other } = searchStationsPartitioned('', ['NJT']);
    expect(matched).toEqual([]);
    expect(other).toEqual([]);
  });

  it('returns empty arrays when systems is empty', () => {
    const { matched, other } = searchStationsPartitioned('penn', []);
    expect(matched).toEqual([]);
    expect(other).toEqual([]);
  });

  it('partitions results into matched and other systems', () => {
    const { matched, other } = searchStationsPartitioned('new', ['NJT'], 100);
    for (const station of matched) {
      expect(station.system).toBe('NJT');
    }
    for (const station of other) {
      expect(station.system).not.toBe('NJT');
    }
  });

  it('does not duplicate stations between matched and other', () => {
    const { matched, other } = searchStationsPartitioned('penn', ['NJT'], 100);
    const matchedCodes = new Set(matched.map(s => s.code));
    for (const station of other) {
      expect(matchedCodes.has(station.code)).toBe(false);
    }
  });

  it('combined results match searchStations across available systems', () => {
    const query = 'new';
    const systems: ('NJT' | 'AMTRAK')[] = ['NJT', 'AMTRAK'];
    const { matched, other } = searchStationsPartitioned(query, systems, 100);
    const available = searchStations(query, AVAILABLE_SYSTEMS, 100);
    const partitionedCodes = new Set([...matched, ...other].map(s => s.code));
    expect(partitionedCodes).toEqual(new Set(available.map(s => s.code)));
  });

  it.each([
    ['BART_EMBR', 'BART'],
    ['B03', 'WMATA'],
    ['BNST', 'MBTA'],
    ['NCSGRAYSLK', 'METRA'],
  ] as const)('excludes disabled-only station %s from %s', (query, disabledSystem) => {
    const { matched, other } = searchStationsPartitioned(query, ['NJT', disabledSystem], 100);
    const results = [...matched, ...other];

    expect(results.some(station => station.system === disabledSystem)).toBe(false);
  });

  // SEPTA was re-enabled for the issue #1634 rollout. These are the same station
  // codes that used to sit in the disabled-exclusion table above, so this asserts
  // the flag flip actually reaches the picker rather than just the constant.
  it.each([
    ['SEPR90302', 'SEPTA_RR'],
    ['SEPM1392', 'SEPTA_METRO'],
  ] as const)('surfaces re-enabled station %s for %s', (query, system) => {
    const { matched, other } = searchStationsPartitioned(query, ['NJT', system], 100);
    const results = [...matched, ...other];

    expect(results.some(station => station.code === query)).toBe(true);
    expect(matched.some(station => station.system === system)).toBe(true);
  });

  it('keeps available but unselected systems in the other partition', () => {
    const { matched, other } = searchStationsPartitioned('Christopher Street', ['NJT']);

    expect(matched).toEqual([]);
    expect(other).toEqual([expect.objectContaining({ code: 'PCH', system: 'PATH' })]);
  });

  it('keeps the available entry for a code shared with a disabled system', () => {
    const { matched, other } = searchStationsPartitioned('PVD', ['NJT'], 100);
    const providenceResults = [...matched, ...other].filter(station => station.code === 'PVD');

    expect(providenceResults).toEqual([
      expect.objectContaining({ code: 'PVD', system: 'AMTRAK' }),
    ]);
  });

  it('filters disabled matches before applying partition limits', () => {
    const { matched, other } = searchStationsPartitioned('union station', ['NJT'], 1);

    expect(matched).toEqual([]);
    expect(other).toEqual([
      expect.objectContaining({ code: 'WS', system: 'AMTRAK' }),
    ]);
  });

  it('limits each partition independently', () => {
    const { matched, other } = searchStationsPartitioned('a', ['NJT'], 5);
    expect(matched.length).toBeLessThanOrEqual(5);
    expect(other.length).toBeLessThanOrEqual(5);
  });
});

describe('getGroupedPrimaryStations', () => {
  it('returns groups for all systems when no filter', () => {
    const groups = getGroupedPrimaryStations();
    const systems = groups.map(g => g.system);
    for (const system of SYSTEM_ORDER) {
      if (PRIMARY_STATIONS[system].length > 0) {
        expect(systems).toContain(system);
      }
    }
  });

  it('respects system filter', () => {
    const groups = getGroupedPrimaryStations(['PATH']);
    expect(groups.length).toBe(1);
    expect(groups[0].system).toBe('PATH');
  });

  it('returns only valid Station objects', () => {
    const groups = getGroupedPrimaryStations();
    for (const group of groups) {
      for (const station of group.stations) {
        expect(station.code).toBeTruthy();
        expect(station.name).toBeTruthy();
      }
    }
  });

  it('uses SYSTEM_NAMES for group names', () => {
    const groups = getGroupedPrimaryStations(['NJT']);
    expect(groups[0].name).toBe('NJ Transit');
  });
});

describe('AVAILABLE_SYSTEMS', () => {
  it('excludes every disabled system', () => {
    for (const system of DISABLED_SYSTEMS) {
      expect(AVAILABLE_SYSTEMS).not.toContain(system);
    }
  });

  it('is SYSTEM_ORDER minus the disabled set, preserving order', () => {
    const expected = SYSTEM_ORDER.filter(s => !DISABLED_SYSTEMS.has(s));
    expect(AVAILABLE_SYSTEMS).toEqual(expected);
    expect(AVAILABLE_SYSTEMS.length).toBe(SYSTEM_ORDER.length - DISABLED_SYSTEMS.size);
  });

  it('currently hides BART, WMATA, MBTA, and Metra', () => {
    // SEPTA (RR + Metro) was re-enabled for the issue #1634 rollout; the four
    // remaining systems have no backend collection running.
    expect([...DISABLED_SYSTEMS].sort()).toEqual(['BART', 'MBTA', 'METRA', 'WMATA']);
  });

  it('keeps disabled systems in SYSTEM_ORDER and SYSTEM_NAMES for code lookups', () => {
    // Disabled systems are only hidden from display; persisted/historical data on
    // them must still resolve a name and stay part of the canonical order.
    for (const system of DISABLED_SYSTEMS) {
      expect(SYSTEM_ORDER).toContain(system);
      expect(SYSTEM_NAMES[system]).toBeTruthy();
    }
  });

  it('grouping through AVAILABLE_SYSTEMS yields no disabled-system groups', () => {
    // The picker's default (all-on) path passes AVAILABLE_SYSTEMS to
    // getGroupedPrimaryStations, so disabled-system stations must not appear.
    const groups = getGroupedPrimaryStations(AVAILABLE_SYSTEMS);
    for (const group of groups) {
      expect(DISABLED_SYSTEMS.has(group.system)).toBe(false);
    }
  });
});

describe('ALERT_CAPABLE_SYSTEMS', () => {
  it('is the MTA systems plus NJT and both SEPTA systems', () => {
    // SEPTA is no longer filtered out by DISABLED_SYSTEMS, so the banner now
    // fetches its alerts (backend SERVICE_ALERT_SOURCES covers both).
    expect([...ALERT_CAPABLE_SYSTEMS].sort()).toEqual([
      'LIRR', 'MNR', 'NJT', 'SEPTA_METRO', 'SEPTA_RR', 'SUBWAY',
    ]);
  });

  it('contains no app-wide-disabled systems', () => {
    for (const system of ALERT_CAPABLE_SYSTEMS) {
      expect(DISABLED_SYSTEMS.has(system)).toBe(false);
    }
  });

  it('only lists systems the backend actually serves alerts for', () => {
    // Every entry must be a known transit system (present in SYSTEM_ORDER),
    // guarding against typos that would silently gate the banner off.
    for (const system of ALERT_CAPABLE_SYSTEMS) {
      expect(SYSTEM_ORDER).toContain(system);
    }
  });
});

describe('LINE_SCOPED_ALERT_SYSTEMS', () => {
  it('includes NJT, Subway, and both SEPTA systems while excluding LIRR and MNR', () => {
    // NJT, SUBWAY, SEPTA_RR, and SEPTA_METRO alerts share line-code vocabulary with
    // topology/trains; LIRR and MNR alerts use raw numeric GTFS route_ids (#2097).
    expect([...LINE_SCOPED_ALERT_SYSTEMS].sort()).toEqual([
      'NJT', 'SEPTA_METRO', 'SEPTA_RR', 'SUBWAY',
    ]);
    expect(LINE_SCOPED_ALERT_SYSTEMS).not.toContain('LIRR');
    expect(LINE_SCOPED_ALERT_SYSTEMS).not.toContain('MNR');
  });

  it('is a subset of ALERT_CAPABLE_SYSTEMS', () => {
    for (const system of LINE_SCOPED_ALERT_SYSTEMS) {
      expect(ALERT_CAPABLE_SYSTEMS).toContain(system);
    }
  });
});
