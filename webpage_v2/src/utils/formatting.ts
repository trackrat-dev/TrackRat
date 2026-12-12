import type { Crowding } from '../types';

export function formatDelayText(delayMinutes: number): string {
  if (delayMinutes <= 0) return 'On time';
  if (delayMinutes === 1) return '1 min late';
  return `${delayMinutes} mins late`;
}

/**
 * Pill label for a train that departs on time but arrives late (issue
 * #1527) — distinguishes an en-route slip from a delayed departure.
 * Callers gate on delayMinutes > 0; at 0 this would read "Arrives On time".
 */
export function formatArrivalDelayText(delayMinutes: number): string {
  return `Arrives ${formatDelayText(delayMinutes)}`;
}

export function getStatusBadgeClass(status: string): string {
  const baseClass = 'px-2 py-1 rounded-full text-xs font-semibold';
  switch (status.toLowerCase()) {
    case 'on time':
      return `${baseClass} bg-success/20 text-success`;
    case 'boarding':
      return `${baseClass} bg-accent/20 text-accent`;
    case 'departed':
      return `${baseClass} bg-info/15 text-info`;
    case 'delayed':
      return `${baseClass} bg-warning/20 text-warning`;
    case 'cancelled':
      return `${baseClass} bg-error/20 text-error`;
    case 'arrived':
      return `${baseClass} bg-success/20 text-success`;
    default:
      return `${baseClass} bg-text-muted/15 text-text-secondary`;
  }
}

/**
 * One line about the train's size and how full it is, e.g. "10 cars · Few seats
 * left · more room in the back". Null when neither is known.
 */
export function formatCrowdingLine(
  carCount?: number | null,
  crowding?: Crowding | null
): string | null {
  const parts = [
    carCount != null && carCount > 0
      ? `${carCount} ${carCount === 1 ? 'car' : 'cars'}`
      : null,
    crowding?.summary,
  ].filter(Boolean);
  return parts.length ? parts.join(' · ') : null;
}

/**
 * Data sources whose train_id values are synthetic/opaque GTFS trip IDs rather
 * than rider-facing train numbers (mirrors iOS TrainSystem.syntheticTrainIdSources).
 * NJT, AMTRAK, and SEPTA_RR have real public train numbers.
 */
export const SYNTHETIC_TRAIN_ID_SOURCES: ReadonlySet<string> = new Set([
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
]);

export function isSyntheticTrainId(dataSource?: string | null): boolean {
  return Boolean(dataSource && SYNTHETIC_TRAIN_ID_SOURCES.has(dataSource));
}

export interface TrainDisplayTitleParams {
  trainId: string;
  dataSource?: string | null;
  observationType?: string | null;
  lineName?: string | null;
  destination?: string | null;
}

/**
 * User-facing display title for a train.
 * - Real train-number systems (NJT, AMTRAK, SEPTA_RR): "Train 3515", or "Train TBD"
 *   when observationType === 'SCHEDULED'.
 * - Synthetic train-ID systems (SUBWAY, PATH, SEPTA_METRO, etc.):
 *   "{lineName} to {destination}", falling back cleanly to destination or lineName.
 */
export function formatTrainDisplayTitle({
  trainId,
  dataSource,
  observationType,
  lineName,
  destination,
}: TrainDisplayTitleParams): string {
  if (isSyntheticTrainId(dataSource)) {
    const cleanLine = lineName?.trim();
    const cleanDest = destination?.trim();
    if (cleanLine && cleanDest) {
      return `${cleanLine} to ${cleanDest}`;
    }
    return cleanDest || cleanLine || 'Train';
  }
  return observationType === 'SCHEDULED' ? 'Train TBD' : `Train ${trainId}`;
}
