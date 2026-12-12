import { formatTrainDisplayTitle, isSyntheticTrainId } from './formatting';

/**
 * Share utilities using Web Share API with clipboard fallback
 */

const DEFAULT_SHARE_ORIGIN = 'https://apiv2.trackrat.net';

function getShareOrigin(): string {
  const apiBase = import.meta.env.VITE_API_BASE_URL;
  if (apiBase) {
    try {
      return new URL(apiBase).origin;
    } catch {
      // Relative or invalid URL — fall back to production share host.
    }
  }
  return DEFAULT_SHARE_ORIGIN;
}

export interface ShareData {
  title: string;
  text: string;
  url: string;
}

/**
 * Check if Web Share API is supported
 */
export function isShareSupported(): boolean {
  return typeof navigator !== 'undefined' && 'share' in navigator;
}

/**
 * Share content using Web Share API or fallback to clipboard
 * Returns true if share was successful, false otherwise
 */
export async function share(data: ShareData): Promise<boolean> {
  try {
    if (isShareSupported()) {
      await navigator.share({
        title: data.title,
        text: data.text,
        url: data.url,
      });
      return true;
    } else {
      // Fallback: copy URL to clipboard
      await copyToClipboard(data.url);
      return true;
    }
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') {
      return false;
    }
    console.warn('Share failed:', error);
    return false;
  }
}

/**
 * Copy text to clipboard
 */
async function copyToClipboard(text: string): Promise<void> {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    await navigator.clipboard.writeText(text);
  } else {
    // Fallback for older browsers
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand('copy');
    document.body.removeChild(textarea);
  }
}

/**
 * Build share data for a train.
 * Emits `/share/train/{train_id}` on the API host so unfurlers (iMessage, Slack, etc.)
 * receive dynamic OG previews and iOS Universal Links route straight into the app.
 */
export function buildTrainShareData(params: {
  trainId: string;
  origin: string;
  destination: string;
  from?: string;
  to?: string;
  journeyDate?: string;
  dataSource?: string;
  lineName?: string;
  observationType?: string;
}): ShareData {
  const {
    trainId,
    origin,
    destination,
    from,
    to,
    journeyDate,
    dataSource,
    lineName,
    observationType,
  } = params;
  const url = new URL(`/share/train/${encodeURIComponent(trainId)}`, getShareOrigin());

  if (journeyDate) url.searchParams.set('date', journeyDate);
  if (from) url.searchParams.set('from', from);
  if (to) url.searchParams.set('to', to);
  if (dataSource) url.searchParams.set('data_source', dataSource);

  const displayTitle = formatTrainDisplayTitle({
    trainId,
    dataSource,
    observationType,
    lineName,
    destination,
  });
  const textSubject = isSyntheticTrainId(dataSource)
    ? lineName?.trim() || 'this train'
    : displayTitle;

  return {
    title: `${displayTitle} - TrackRat`,
    text: `Check out ${textSubject} from ${origin} to ${destination} on TrackRat`,
    url: url.toString(),
  };
}
