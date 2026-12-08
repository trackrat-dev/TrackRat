# TrackRat Web Frontend (webpage_v2)

> Mobile-first React web application for transit tracking with minimal dependencies and simple polling-based real-time updates.

## Technology Stack

- **Framework**: React 19.3 + TypeScript 7.0 + PWA (vite-plugin-pwa 2.0)
- **Build Tool**: Vite 8.4 (fast dev server, optimized builds; needs Node 20.19+ / 22.12+)
- **Styling**: Tailwind CSS 4.3 (utility-first, custom design system)
- **State Management**: Zustand 5.0 (lightweight, no boilerplate)
- **Routing**: React Router DOM 7.18
- **Date Handling**: date-fns 4.4
- **HTTP Client**: Native `fetch` (no axios)
- **Maps**: MapLibre GL 6.20 + react-map-gl 8.1 (shared setup in `src/utils/maplibre.ts`)
- **Deployment**: Cloudflare Workers Static Assets (`scripts/deploy-webpage.sh`, `wrangler.jsonc`)

## Architecture Patterns

### State Management (Zustand)
- **Global Store**: `src/store/appStore.ts` - single store for entire app
- **Pattern**: Direct state mutations via actions (no reducers)
- **Persistence**: Syncs with localStorage via `storageService`
- **No Props Drilling**: Components access store directly via `useAppStore` hook

### Component Structure
- **Functional Components**: All components use hooks (no class components)
- **Colocation**: Keep related logic together; small view-models live in the view file. Genuinely shared hooks (e.g. `usePolling`, `useBackNavigation`) live in `utils/`.
- **Composition**: Small, focused components composed into pages
- **No Component Libraries**: All UI components are custom-built

### Data Flow
```
API Service (fetch + cache)
  → Component (useEffect polling)
  → Local State (useState)
  → Render
```

### LocalStorage Persistence
- **Service**: `src/services/storage.ts` (singleton pattern)
- **Keys**:
  - `trackrat:recentTrips` - last 10 trips, sorted by usage
  - `trackrat:favorites` - favorite stations, sorted by date added
  - `trackrat:favoriteRoutes` - favorite routes
  - `trackrat:lastRoute` - last selected from/to pair (auto-restored on mount)
  - `trackrat:systems` - enabled transit systems (entries in `DISABLED_SYSTEMS` are stripped on load)
  - `trackrat:homeStation` - home station for quick access
  - `trackrat:workStation` - work station for quick access
  - `trackrat:homeWorkNudgeDismissed` - whether the Home/Work setup nudge was dismissed
  - `trackrat:tripHistory` - trip search history
  - `trackrat:mapExpanded` - route map expand/collapse preference (default collapsed)
- **Pattern**: Store serializes/deserializes, handles errors gracefully

## Design System

### Colors (index.css @theme)
- **Primary**: Brown gradient (`#8B5A3C` → `#D4753E`)
- **Accent**: Burnt orange (`#CC5500`)
- **Background**: Light cream (`#F5F1E8`)
- **Surface**: Darker cream (`#EAE3D2`)
- **Success**: Olive green (`#6B8E23`), **Warning**: Orange (`#D4753E`), **Error**: Dark red (`#A52A2A`)
- **Text**: Warm dark tones (`#2D1B0E` primary, `#4A3728` secondary, `#7B6C5D` muted)

### Glassmorphism Pattern
```tsx
className="bg-surface/70 backdrop-blur-xl border border-text-muted/20 rounded-2xl"
```

### Typography
- System font stack (Apple → Segoe → Roboto fallback)
- Headlines: 24-28px, semi-bold
- Body: 16px base
- Mobile-first sizing

### Spacing
- 8px grid system (Tailwind's default)
- Consistent padding: `px-4 py-3` for cards
- Gap utilities: `gap-2`, `gap-4` for flex/grid

## API Integration

### Base Configuration (src/services/api.ts)
- **Production**: `https://apiv2.trackrat.net/api/v2`
- **Override**: Set `VITE_API_BASE_URL` env var to use a different base URL (e.g., staging)
- **Cache Duration**: 2 minutes for cacheable endpoints
- **Cache Strategy**: In-memory Map with timestamp checks

### Polling Pattern
Use the shared `usePolling` hook (`utils/usePolling.ts`) rather than a raw `setInterval`.
It runs the callback on mount then every 30s (`DEFAULT_POLLING_INTERVAL_MS`), passes an
`AbortSignal` (aborted on unmount, dependency change, and each new tick), and pauses on
hidden tabs / resumes on focus.
```tsx
import { usePolling } from '../utils/usePolling';

usePolling(async (signal) => {
  const data = await apiService.getDepartures(from, { to, signal });
  setTrains(data.departures);
}, [from, to]);
```

### Error Handling
- Try/catch in API service
- Graceful degradation (show cached data if available)
- User-friendly error messages via `ErrorMessage` component

### Endpoints Used
1. `GET /trips/search?from={code}&to={code}&limit=50&hide_departed=true&date={YYYY-MM-DD}` (departure/trip list, optional date)
   - `GET /trains/departures?from={code}&to={code}&limit={n}&data_sources={src}&lines={a,b}&date={YYYY-MM-DD}&hide_departed=true` (station board + Route Status upcoming departures; uncached, 30s polling). Only `from` and `limit` are always sent — the rest are set when the caller supplies them.
   - `GET /trains/recent-departures?from={code}&to={code}&window_minutes=120&data_sources={src}&lines={a,b}&limit={n}` (recently-departed trains for the Route Status timeline; uncached, 30s polling)
   - `lines` scopes a shared-terminal route to specific line codes on the line-detail view; filtered server-side before the limit
2. `GET /trains/{trainId}?date={YYYY-MM-DD}&data_source={src}&from_station={code}` (train details, polled every 30s; `data_source`/`from_station` disambiguate a train number shared across systems)
3. `GET /trains/{trainId}/history?days=365&from_station={code}&to_station={code}` (historical performance)
4. `GET /predictions/track?station_code={code}&train_id={id}&journey_date={date}` (optional, fail-silent)
5. `GET /predictions/supported-stations` (cached, determines which stations show predictions)
6. `GET /predictions/delay?train_id={id}&station_code={code}&journey_date={date}` (delay forecast, fail-silent)
7. `GET /routes/summary?scope=route&from_station={code}&to_station={code}[&lines={a,b}]` (optional, fail-silent; `lines` scopes the line-detail view)
   - `GET /routes/summary?scope=train&train_id={id}&from_station={code}&to_station={code}` (train-scoped summary on the details page)
8. `GET /routes/summary?scope=network[&data_source={src}]` (network-wide summary; optional `data_source` scopes it to one system for the system detail page)
9. `GET /routes/history?from_station={code}&to_station={code}&data_source={src}&days={n}` (route performance)
10. `GET /routes/congestion` (network congestion, 60s polling on status page)
11. `GET /alerts/service?data_source={src}` (MTA service alerts, cached 2min)
12. `POST /feedback` (user feedback submission)

## Key File Locations

```
webpage_v2/
├── src/
│   ├── components/          # Reusable UI components
│   │   ├── Layout.tsx       # App shell with header + navigation
│   │   ├── Navigation.tsx   # Bottom tab bar (mobile-first)
│   │   ├── StationPicker.tsx # Searchable station selector (grouped by system)
│   │   ├── TrainCard.tsx    # Departure list item (visual states: departed/boarding/cancelled/scheduled)
│   │   ├── StopCard.tsx     # Individual stop in train details (timing hierarchy)
│   │   ├── JourneyStopList.tsx # Stops trimmed to the rider's journey, with previous/later toggles
│   │   ├── TrackPredictionBar.tsx # Track/platform predictions
│   │   ├── ShareButton.tsx  # Web Share API with clipboard fallback
│   │   ├── LoadingSpinner.tsx
│   │   ├── Skeleton.tsx     # Loading skeleton placeholders
│   │   ├── DelayForecastCard.tsx  # Delay/cancellation forecast
│   │   ├── FeedbackModal.tsx     # In-app feedback submission
│   │   ├── HistoricalPerformance.tsx # Train history + track distribution
│   │   ├── ServiceAlertBanner.tsx # MTA service alerts (collapsible)
│   │   ├── TransferTripCard.tsx  # Multi-leg trip result card
│   │   ├── RouteMap.tsx          # MapLibre GL route map
│   │   ├── CongestionMap.tsx     # MapLibre GL network congestion map
│   │   ├── SimilarTrainsPanel.tsx # Similar trains suggestion panel
│   │   ├── TrainDistributionChart.tsx # Track distribution chart
│   │   ├── DeparturesTimeline.tsx # Recent (dimmed) + NOW divider + upcoming departures (Route Status)
│   │   ├── SubwayLineChips.tsx  # Subway line badge chips
│   │   ├── StatusBadge.tsx      # Status badge (delayed/on-time/cancelled)
│   │   ├── TimeDisplay.tsx      # Formatted time display
│   │   ├── icons.tsx            # Shared SVG icon components
│   │   ├── ErrorBoundary.tsx     # React error boundary
│   │   └── ErrorMessage.tsx
│   ├── pages/              # Route components
│   │   ├── LandingPage.tsx        # Marketing landing (/, hero CTAs, open-source section, quick search)
│   │   ├── TripSelectionPage.tsx  # Station selection (/departures)
│   │   ├── TrainListPage.tsx      # Departures for route (filter, summary, date picker)
│   │   ├── TrainDetailsPage.tsx   # Stop-by-stop view (predictions, history, alerts)
│   │   ├── StationDetailsPage.tsx # Single-station view (/station/:code)
│   │   ├── RouteStatusPage.tsx    # Route/line performance over time (/route/:from/:to and /line/:lineId)
│   │   ├── SystemDetailPage.tsx   # Per-system details: map, summary, alerts, routes list (/system/:system)
│   │   ├── NetworkStatusPage.tsx  # System-wide congestion overview
│   │   ├── TripDetailsPage.tsx    # Multi-leg trip details view
│   │   ├── TripHistoryPage.tsx    # Trip search history
│   │   └── FavoritesPage.tsx      # Manage favorite stations
│   ├── services/
│   │   ├── api.ts          # API client with caching
│   │   └── storage.ts      # localStorage wrapper
│   ├── store/
│   │   └── appStore.ts     # Zustand global state
│   ├── data/
│   │   ├── stations.ts     # Static station list (2300+ stations, 13 transit systems); DISABLED_SYSTEMS / AVAILABLE_SYSTEMS hide app-wide-disabled systems (currently BART, WMATA, MBTA, Metra — mirrors backend TRACKRAT_DISABLED_DATA_SOURCES). SEPTA is enabled for the #1634 rollout; the production backend cut over on 2026-08-09 (PR #1789), so both environments serve it
│   │   ├── routeTopology.ts # Route topology for smart search and filtering
│   │   └── subwayLines.ts  # Subway line definitions and color mappings
│   ├── types/
│   │   └── index.ts        # TypeScript interfaces
│   └── utils/
│       ├── congestion.ts   # Congestion map data helpers
│       ├── date.ts         # Time/date formatting pinned to Eastern Time (America/New_York), not the browser zone
│       ├── formatting.ts   # Status badge classes, delay/crowding text, train display titles (synthetic-ID sources)
│       ├── maplibre.ts     # MapLibre GL namespace + worker URL setup (shared by both maps)
│       ├── ratsense.ts     # AI journey predictions (RatSense)
│       ├── routes.ts       # Route path helpers + compact /trip URL builders
│       ├── share.ts        # Web Share API helper + train URL builder
│       ├── stationSelection.ts # Personalized "Your stations" picker (Home/Work/favorite/recent)
│       ├── trainSearch.ts  # Train search and filtering logic
│       ├── trips.ts        # TripOption → Train conversion (shared by departures list + timeline)
│       ├── useBackNavigation.ts # Back-navigation hook
│       └── usePolling.ts   # Shared 30s polling hook (AbortSignal + visibility pause/resume)
├── public/                 # Static assets
├── index.html             # SPA entry point
├── vite.config.ts         # Build config (PWA, Workbox, path aliases)
└── src/index.css          # Design system tokens (Tailwind CSS 4 @theme)
```

## Routes

- `/` - Landing page (marketing, open-source info)
- `/departures` - Trip selection (origin + destination pickers, last route restore)
- `/trains/:from/:to` - Train list for route (filter, summary, date picker, alerts). Optional `?data_source&lines` scopes the board to one line (built by `buildDeparturesUrl`): the scoped form fetches `/trains/departures` with a server-side `lines` filter instead of the combined `/trips/search`, and scopes the summary and service alerts to match. Without `lines` the behaviour is unchanged.
- `/train/:trainId/:from?/:to?` - Train details (predictions, history, alerts)
- `/station/:code` - Single-station details view
- `/trip` - Multi-leg trip details view (transfer connections); compact URL `?date&legs&walk` with `legs` as `dataSource:trainId:boardingCode:alightingCode` (legacy `?trip=<JSON>` still parsed)
- `/route/:from/:to` - Route performance history (7d/30d/90d)
- `/line/:lineId` - Line performance (same view as `/route`, driven by a topology line id; uses the line's first/last stations as endpoints)
- `/system/:system` - System details (system-scoped congestion map, operations summary, service alerts, tappable routes list → `/line/:lineId`)
- `/status` - Network-wide congestion overview by system (each system links to `/system/:system`)
- `/favorites` - Manage favorite stations
- `/history` - Trip search history
- `*` - Any unmatched path redirects to `/departures`

**Base Path**: `/` (hosted at `trackrat.net`)

## Development Workflow

### Local Development
```bash
cd webpage_v2
npm install
npm run dev        # Starts on http://localhost:3000
```

### Building
```bash
npm run build      # TypeScript compile + Vite build
npm run preview    # Preview production build locally
```

### Deployment
- **Automatic**: Cloud Build triggers (`infra_v2/terraform-webpage/`) fire on push when `webpage_v2/` **or the branch's own cloudbuild config** changes — `main` → Worker `trackrat-webpage-staging` (`staging.trackrat.net`), `production` → Worker `trackrat-webpage-production` (`trackrat.net` / `www.trackrat.net`). The cloudbuild file is in the path filter because its `_API_BASE_URL` substitution is baked into the bundle as `VITE_API_BASE_URL` at build time: change that alone and, without the filter, nothing redeploys and the live site keeps calling the old API host
- **Manual**: `./scripts/deploy-webpage.sh [staging|production] [--cloudflare-only] [--dry-run]` from repo root (defaults to production; needs `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`). A bare `production` run is always refused: the production Worker's custom domains serve `trackrat.net` directly (no GCS fallback), so a run here deploys the local build straight to the live site. Push to the `production` branch instead; `--cloudflare-only` acknowledges deliberately deploying the local build to the live site
- **Config**: `wrangler.jsonc` — Worker names, custom domains, and `assets.not_found_handling: "single-page-application"`. No `main` entry point, so nothing is billed as a Worker invocation
- **Serving policy**: `public/_headers` — `/` and the service worker get `no-store`, `/assets/*` gets `max-age=1yr, immutable`, `/*` gets HSTS, and the extensionless AASA file gets `Content-Type: application/json`. There is deliberately **no** `_redirects`: Cloudflare follows redirects even when an asset exists, so an SPA catch-all would shadow every hashed asset — and `not_found_handling` already covers deep links. `vite.config.test.ts` asserts all of this against a real build
- **SPA deep links**: `/trains/TR/NY` and shared `/train/...` links resolve to the app shell with an explicit **200**, an improvement on the GCS load balancer's 404-with-body

## Common Patterns

### Fetching Train Data
```tsx
const [trains, setTrains] = useState<Train[]>([]);
const [loading, setLoading] = useState(true);
const [error, setError] = useState<string | null>(null);

usePolling(async (signal) => {
  try {
    setLoading(true);
    const data = await apiService.getDepartures(from, { to, signal });
    setTrains(data.departures);
    setError(null);
  } catch (err) {
    if ((err as Error).name !== 'AbortError') setError((err as Error).message);
  } finally {
    setLoading(false);
  }
}, [from, to]);
```

### Status Badge Colors
Use `getStatusBadgeClass()` from `utils/formatting.ts`:
- Scheduled → Green
- Boarding → Orange
- Departed → Blue
- Delayed → Yellow
- Cancelled → Red

### Time Formatting
- `formatTime()` - "3:45 PM"
- `formatDate()` - "Jan 15, 2025"
- `getDelayMinutes()` - Calculate delay from scheduled vs actual
- `isToday()` - Check if date string is today
- `getTodayDateString()` - "2025-01-15" format

## Key Constraints

### What This App Does NOT Have
- **No WebSocket** - Simple 30-second polling instead
- **No Push Notifications** - Browser notifications not implemented
- **Minimal Maps** - MapLibre GL JS, lazy-loaded, CARTO Positron light tiles, no API key: `RouteMap` inline on TrainListPage (collapsed by default) and `CongestionMap` on NetworkStatusPage and SystemDetailPage
- **No Backend Auth** - Stateless, no user accounts

### Intentional Simplifications
- **Polling over WebSocket**: Simpler, no connection management
- **In-Memory Cache**: No IndexedDB, clears on refresh
- **LocalStorage Only**: No backend user preferences
- **Static Station List**: No dynamic station API calls
- **Minimal Code Splitting**: `React.lazy()` used for heavy components (e.g., RouteMap)

## Data Model

### Station
```typescript
type TransitSystem = 'NJT' | 'AMTRAK' | 'PATH' | 'PATCO' | 'LIRR' | 'MNR' | 'SUBWAY' | 'METRA' | 'WMATA' | 'BART' | 'MBTA' | 'SEPTA_RR' | 'SEPTA_METRO';

interface Station {
  code: string;           // "NY", "PNK", "S127", etc.
  name: string;           // "New York Penn Station", "Newark PATH"
  system?: TransitSystem; // Transit system this station belongs to
  coordinates?: {         // Optional GPS coordinates
    lat: number;
    lon: number;
  };
}
```

### Train (Departure List)
```typescript
interface Train {
  train_id: string;           // "3515" or "A2121"
  journey_date: string;       // "2025-01-15"
  line: LineInfo;             // { code, name, color }
  destination: string;        // Terminal station name
  departure: StationTiming;   // Origin timing
  arrival: StationTiming;     // Destination timing
  train_position?: { ... };   // Current location (at_station_code, etc.)
  data_freshness: { ... };    // Last updated info
  data_source: TransitSystem;
  observation_type: 'OBSERVED' | 'SCHEDULED';
  is_cancelled: boolean;
}
```

### Stop (Train Details)
```typescript
interface Stop {
  station: StationInfo;
  stop_sequence: number;
  scheduled_arrival?: string;
  scheduled_departure?: string;
  updated_arrival?: string;      // Estimated/updated time from provider
  updated_departure?: string;
  actual_arrival?: string;
  actual_departure?: string;
  predicted_arrival?: string;    // ML-predicted arrival
  predicted_arrival_samples?: number;
  track?: string;
  track_assigned_at?: string;
  has_departed_station: boolean;
}
```

### OperationsSummaryResponse
```typescript
interface OperationsSummaryResponse {
  headline: string;         // Short summary for collapsed view
  body: string;             // Detailed summary (2-4 sentences)
  scope: 'network' | 'route' | 'train';
  time_window_minutes: number;
  data_freshness_seconds: number;
  generated_at: string;
}
```

### PlatformPrediction (Track Predictions)
```typescript
interface PlatformPrediction {
  platform_probabilities: Record<string, number>; // "1": 0.85
  primary_prediction: string;                     // "1"
  confidence: number;                             // 0.85
  top_3: string[];                                // ["1", "2", "3"]
  model_version: string;
  station_code: string;
  train_id: string;
}
```

## Testing

**Framework**: Vitest 5.x + React Testing Library + jsdom

```bash
npm test          # Run all tests once
npm run test:watch  # Watch mode for development
```

**Test files**: Colocated with source (`*.test.ts` next to source file)
**Setup**: `src/test/setup.ts` loads `@testing-library/jest-dom/vitest` matchers

## Naming Conventions

- **Files**: PascalCase for components (`TrainCard.tsx`), camelCase for utils (`date.ts`)
- **Components**: PascalCase (`StationPicker`, `TrainDetailsPage`)
- **Functions**: camelCase (`formatTime`, `getDepartures`)
- **Types**: PascalCase (`Train`, `Station`, `DeparturesResponse`)
- **CSS Classes**: Tailwind utilities only (no custom classes)

## Mobile-First Approach

- Design for 375px viewport first (iPhone SE)
- Bottom navigation (not top tabs)
- Large touch targets (min 44px height)
- Sticky headers on scroll
- Safe area insets for notched devices

## Performance Targets

- **Bundle Size**: <200KB gzipped (currently ~107KB)
- **First Contentful Paint**: <2s
- **Time to Interactive**: <3s
- **3G Network**: App remains usable on slow connections
- **Cache Hit Rate**: ~80% on typical usage (2min cache)

## Common Tasks

### Add a New Page
1. Create component in `src/pages/NewPage.tsx`
2. Add route in `src/App.tsx`
3. Add navigation link in `src/components/Navigation.tsx`

### Add a New API Endpoint
1. Define types in `src/types/index.ts`
2. Add method to `APIService` class in `src/services/api.ts`
3. Use in component via `apiService.methodName()`

### Modify Design System
1. Update `src/index.css` `@theme` block for colors/spacing
2. Update `src/components/Layout.tsx` for global styles
3. No CSS files needed (Tailwind only)

## Differences from iOS/Android Apps

| Feature | iOS/Android | Web |
|---------|-------------|-----|
| **Real-time Updates** | 30s polling + push | 30s polling |
| **Notifications** | APNs/FCM push | None |
| **Live Activities** | WidgetKit/Widgets | None |
| **Offline Mode** | Core Data cache | PWA service worker (Workbox) |
| **Maps** | MapKit/Google Maps | MapLibre GL (inline route map + congestion map) |
| **Background Refresh** | Yes | No |
| **Install** | App Store | PWA install prompt |
| **Auth** | Potential | None |
