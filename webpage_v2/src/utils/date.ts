import { differenceInMinutes, parseISO } from 'date-fns';

const EASTERN_TIME_ZONE = 'America/New_York';
const BARE_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const TZ_SUFFIX_RE = /(?:Z|[+-]\d{2}:?\d{2})$/i;

const etTimeFormatter = new Intl.DateTimeFormat('en-US', {
  timeZone: EASTERN_TIME_ZONE,
  hour: 'numeric',
  minute: '2-digit',
  hour12: true,
});

const etIsoDateFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: EASTERN_TIME_ZONE,
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
});

const etDisplayDateFormatter = new Intl.DateTimeFormat('en-US', {
  timeZone: EASTERN_TIME_ZONE,
  month: 'short',
  day: 'numeric',
  year: 'numeric',
});

export function formatTime(dateString: string): string {
  try {
    const date = parseISO(dateString);
    if (Number.isNaN(date.getTime())) return 'N/A';
    return etTimeFormatter.format(date);
  } catch {
    return 'N/A';
  }
}

export function getDelayMinutes(scheduled?: string, actual?: string): number {
  if (!scheduled || !actual) return 0;
  try {
    const scheduledDate = parseISO(scheduled);
    const actualDate = parseISO(actual);
    const diffMs = actualDate.getTime() - scheduledDate.getTime();
    const result = Math.round(diffMs / 60000);
    return Number.isNaN(result) ? 0 : result;
  } catch {
    return 0;
  }
}

export function getTodayDateString(): string {
  return etIsoDateFormatter.format(new Date());
}

export function isToday(dateString: string): boolean {
  if (BARE_DATE_RE.test(dateString)) {
    return dateString === getTodayDateString();
  }
  if (TZ_SUFFIX_RE.test(dateString)) {
    const date = parseISO(dateString);
    if (!Number.isNaN(date.getTime())) {
      return etIsoDateFormatter.format(date) === getTodayDateString();
    }
  }
  const bare = dateString.slice(0, 10);
  if (!BARE_DATE_RE.test(bare)) return true;
  return bare === getTodayDateString();
}

/**
 * Human-readable countdown to a departure/arrival.
 * Returns `null` when the time is in the past or more than 90 minutes away,
 * `'now'` when it is 0-1 minutes out, and `'in N min'` otherwise.
 */
export function formatRelativeMinutes(dateString: string, now: Date = new Date()): string | null {
  try {
    const minutes = differenceInMinutes(parseISO(dateString), now);
    if (Number.isNaN(minutes) || minutes < 0 || minutes > 90) return null;
    if (minutes <= 1) return 'now';
    return `in ${minutes} min`;
  } catch {
    return null;
  }
}

export function formatDate(dateString: string): string {
  try {
    // Parse bare YYYY-MM-DD at noon UTC so Eastern Time keeps the same calendar day
    // regardless of the browser's local timezone.
    const date = parseISO(BARE_DATE_RE.test(dateString) ? `${dateString}T12:00:00Z` : dateString);
    if (Number.isNaN(date.getTime())) return dateString;
    return etDisplayDateFormatter.format(date);
  } catch {
    return dateString;
  }
}
