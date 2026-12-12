import { describe, it, expect, vi, afterEach } from 'vitest';
import { formatTime, getDelayMinutes, getTodayDateString, isToday, formatDate, formatRelativeMinutes } from './date';

describe('formatTime', () => {
  it('formats ISO datetime in Eastern Time (EST and EDT)', () => {
    expect(formatTime('2025-01-15T14:30:00Z')).toBe('9:30 AM');
    expect(formatTime('2025-07-15T14:30:00Z')).toBe('10:30 AM');
    expect(formatTime('2026-11-29T01:30:00Z')).toBe('8:30 PM');
  });

  it('returns "N/A" for invalid date strings', () => {
    expect(formatTime('not-a-date')).toBe('N/A');
    expect(formatTime('')).toBe('N/A');
  });
});

describe('getDelayMinutes', () => {
  it('returns 0 when either arg is missing', () => {
    expect(getDelayMinutes(undefined, '2025-01-15T14:30:00Z')).toBe(0);
    expect(getDelayMinutes('2025-01-15T14:30:00Z', undefined)).toBe(0);
    expect(getDelayMinutes(undefined, undefined)).toBe(0);
  });

  it('calculates positive delay (actual after scheduled)', () => {
    const scheduled = '2025-01-15T14:00:00Z';
    const actual = '2025-01-15T14:05:00Z';
    expect(getDelayMinutes(scheduled, actual)).toBe(5);
  });

  it('calculates negative delay (early arrival)', () => {
    const scheduled = '2025-01-15T14:10:00Z';
    const actual = '2025-01-15T14:05:00Z';
    expect(getDelayMinutes(scheduled, actual)).toBe(-5);
  });

  it('returns 0 for matching times', () => {
    const time = '2025-01-15T14:00:00Z';
    expect(getDelayMinutes(time, time)).toBe(0);
  });

  it('returns 0 for invalid date strings', () => {
    expect(getDelayMinutes('bad', 'data')).toBe(0);
  });
});

describe('getTodayDateString', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('returns date in YYYY-MM-DD format', () => {
    const result = getTodayDateString();
    expect(result).toMatch(/^\d{4}-\d{2}-\d{2}$/);
  });

  it('returns Eastern Time calendar date after UTC midnight rollover (EST)', () => {
    vi.useFakeTimers();
    // 2026-11-29T01:30:00Z is 20:30 EST on 2026-11-28 (UTC is already Nov 29)
    vi.setSystemTime(new Date('2026-11-29T01:30:00Z'));
    expect(getTodayDateString()).toBe('2026-11-28');
  });

  it('returns Eastern Time calendar date after UTC midnight rollover (EDT)', () => {
    vi.useFakeTimers();
    // 2026-07-01T03:30:00Z is 23:30 EDT on 2026-06-30; 04:00Z is midnight EDT on 2026-07-01
    vi.setSystemTime(new Date('2026-07-01T03:30:00Z'));
    expect(getTodayDateString()).toBe('2026-06-30');
    vi.setSystemTime(new Date('2026-07-01T04:00:00Z'));
    expect(getTodayDateString()).toBe('2026-07-01');
  });
});

describe('isToday', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('returns true for today as bare date string (backend format)', () => {
    const today = getTodayDateString();
    expect(isToday(today)).toBe(true);
  });

  it('returns true for today as full ISO string even after UTC midnight rollover', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-29T01:30:00Z'));
    expect(isToday(new Date().toISOString())).toBe(true);
    expect(isToday('2026-11-28')).toBe(true);
    expect(isToday('2026-11-29')).toBe(false);
  });

  it('returns false for a past date', () => {
    expect(isToday('2020-01-01')).toBe(false);
    expect(isToday('2020-01-01T00:00:00Z')).toBe(false);
  });

  it('returns true for invalid strings (defaults to today)', () => {
    expect(isToday('not-a-date')).toBe(true);
    expect(isToday('')).toBe(true);
  });

  it('uses Eastern calendar date comparison — avoids UTC midnight bug', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2025-01-14T23:30:00Z'));
    expect(getTodayDateString()).toBe('2025-01-14');
    expect(isToday('2025-01-14')).toBe(true);
    expect(isToday('2025-01-15')).toBe(false);
  });

  it('correctly handles bare date vs timezone-aware ISO for the Eastern day', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2025-06-20T12:00:00Z'));
    expect(isToday('2025-06-20')).toBe(true);
    expect(isToday('2025-06-20T04:00:00Z')).toBe(true); // 00:00 EDT Jun 20
    expect(isToday('2025-06-21T03:59:59Z')).toBe(true); // 23:59:59 EDT Jun 20
    expect(isToday('2025-06-20T00:00:00Z')).toBe(false); // 20:00 EDT Jun 19
    expect(isToday('2025-06-21')).toBe(false);
    expect(isToday('2025-06-19')).toBe(false);
  });
});

describe('formatRelativeMinutes', () => {
  // Fixed reference "now" so the tests are independent of the wall clock.
  const now = new Date('2025-01-15T12:00:00Z');

  it('returns null for a time in the past', () => {
    expect(formatRelativeMinutes('2025-01-15T11:55:00Z', now)).toBeNull();
  });

  it("returns 'now' for a time 0-1 minutes away", () => {
    expect(formatRelativeMinutes('2025-01-15T12:00:00Z', now)).toBe('now');
    expect(formatRelativeMinutes('2025-01-15T12:01:00Z', now)).toBe('now');
  });

  it("returns 'in N min' for a time within 90 minutes", () => {
    expect(formatRelativeMinutes('2025-01-15T12:02:00Z', now)).toBe('in 2 min');
    expect(formatRelativeMinutes('2025-01-15T12:45:00Z', now)).toBe('in 45 min');
  });

  it('includes the 90-minute boundary', () => {
    expect(formatRelativeMinutes('2025-01-15T13:30:00Z', now)).toBe('in 90 min');
  });

  it('returns null beyond 90 minutes away', () => {
    expect(formatRelativeMinutes('2025-01-15T13:31:00Z', now)).toBeNull();
  });

  it('returns null for invalid or empty date strings', () => {
    expect(formatRelativeMinutes('not-a-date', now)).toBeNull();
    expect(formatRelativeMinutes('', now)).toBeNull();
  });

  it('defaults to the current time when "now" is omitted', () => {
    const in30 = new Date(Date.now() + 30 * 60000).toISOString();
    expect(formatRelativeMinutes(in30)).toMatch(/^in (29|30) min$/);
  });
});

describe('formatDate', () => {
  it('formats bare YYYY-MM-DD dates without timezone shift', () => {
    expect(formatDate('2025-01-15')).toBe('Jan 15, 2025');
  });

  it('formats ISO datetime in Eastern Time', () => {
    expect(formatDate('2025-01-15T14:30:00Z')).toBe('Jan 15, 2025');
    // 2026-11-29T01:30:00Z is 8:30 PM EST on Nov 28
    expect(formatDate('2026-11-29T01:30:00Z')).toBe('Nov 28, 2026');
  });

  it('returns original string for invalid dates', () => {
    expect(formatDate('not-a-date')).toBe('not-a-date');
  });
});
