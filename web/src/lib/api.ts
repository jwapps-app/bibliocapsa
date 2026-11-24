import type { components } from "./api-types";

// API types come from the backend's OpenAPI schema: `npm run gen:types`
// regenerates ./api-types.ts, and CI fails if it is stale. A type is written by
// hand here only where the server's schema is deliberately loose (free-form
// JSON such as a saved view's config, or a Calibre library's custom columns)
// or where the route does not declare its response yet.
type Schemas = components["schemas"];

const BASE = typeof window === "undefined" ? (process.env.API_URL ?? "http://bibliocapsa:8000") : "";

export type Author = Schemas["Author"];
export type SeriesRef = Schemas["SeriesRef"];
export type TagRef = Schemas["TagRef"];
export type FormatRef = Schemas["FormatRef"];

export type BookSummary = Schemas["BookSummary"];
export interface CustomColumn { label: string; name: string; datatype: string; is_multiple: boolean; value: any; }
export type BookDetail = Omit<Schemas["BookDetail"], "custom"> & { custom?: CustomColumn[] };
export type NativeBook = Schemas["NativeBook"];
export type NativeBookUpdate = Schemas["NativeBookUpdate"];
export type PaginatedBooks = Schemas["PaginatedBooks"];
export type SeriesSummary = Schemas["SeriesSummary"];
export type TagDetail = Schemas["TagDetail"];
export type HealthResponse = Schemas["HealthResponse"];
/** A saved view's filters, keyed by NAME so the iOS app can resolve it offline.
 *  Clients ignore fields they don't support rather than failing. */
export interface SavedViewConfig {
  status?: "unread" | "reading" | "read" | null;
  format?: "all" | "physical" | "digital";
  filter?: { type: "series" | "author" | "tag"; value: string } | null;
  search?: string | null;
  sort_by?: string;
  sort_dir?: "asc" | "desc";
  collapse_series?: boolean;
  layout?: "grid" | "list";
}
export type SavedView = Omit<Schemas["SavedView"], "config"> & { config: SavedViewConfig };
export interface CurrentUser { id: number; name: string; username: string; email?: string; role: string; kindle_email?: string | null; theme?: string | null; font?: string | null; }
export type Loan = Schemas["Loan"];


// ── Response shapes for endpoints without a dedicated section above ──
export type ReadingMap = Schemas["ReadingColumnMap"];
export type ReadHistoryEntry = Schemas["ReadHistoryEntry"];
export type ReadingGoal = Schemas["ReadingGoal"];
export type YearReviewBook = Schemas["YearBook"];
export type YearReview = Schemas["YearReview"];
export type WishlistItem = Schemas["WishlistItem"];
export type Shelf = Schemas["Shelf"];
export type ShelfBook = Schemas["ShelfBook"];
/** Sidebar nav counts: books, series, authors, genres, lending, wishlist. */
/** Sidebar badge counts. Partial: the sidebar renders before they arrive. */
export type NavCounts = Partial<Schemas["NavCounts"]>;
export type CurrentlyReading = Schemas["CurrentlyReading"];
export type SearchResult = Schemas["SearchResult"];
export type SearchResponse = Schemas["SearchResponse"];
/** App settings as the admin sees them (secrets masked). */
export type SettingsView = Schemas["SettingsView"];
/** Fields left out are unchanged; "" clears a token or password. */
export type SettingsUpdate = Schemas["SettingsUpdate"];
/** Bulk cover/metadata enrichment of physical books (settings page). */
export interface NativeEnrichJob {
  running: boolean; total: number; processed: number;
  succeeded: number; no_match: number; errors: number;
  current: string | null; finished_at: string | null;
  library: { total: number; with_cover: number; no_match: number } | null;
}
/** A row of the admin account list. */
export type Account = CurrentUser & { genres?: string[]; can_delete?: boolean };
export type ImportResult = Schemas["ImportResult"];
export type ImportStatus = Schemas["ImportStatus"];
export type ImportSummary =
  | { imported: false }
  | {
      imported: true; total: number; matched_to_calibre: number; native_books: number;
      dual_format: number; shelves: number; ratings: number; imported_at: string | null;
    };
export interface ImportShelfPreview {
  shelves: { name: string; count: number }[]; saved_physical: string[]; auto_enrich: boolean;
}
export interface ImportUndoResult {
  status: string; shelves_removed: number; native_books_removed: number; ownership_reverted: number;
}

// Shared cache for api.me() — see its comment.
let _me: { p: Promise<CurrentUser | null>; ts: number } | null = null;

/** Thrown by request() for every non-2xx response. `message` is what the UI
 *  shows: the server's `detail` when it sent one, else the caller's fallback. */
export class ApiError extends Error {
  /** HTTP status code. */
  readonly status: number;
  /** The server's `detail` string, or null when the response had none. */
  readonly detail: string | null;
  /** The raw response text, for the few callers that show it as is. */
  readonly body: string;
  constructor(status: number, message: string, detail: string | null, body: string) {
    super(message);
    Object.setPrototypeOf(this, ApiError.prototype);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.body = body;
  }
}

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "DELETE";
  /** Sent as JSON. */
  body?: unknown;
  /** Sent untouched (multipart upload); the browser sets the Content-Type. */
  form?: FormData;
  /** Error message when the server sends no `detail`. Defaults to
   *  "<status>: <path>" for a GET and "Request failed (<status>)" otherwise. */
  fallback?: string | ((status: number) => string);
  /** false for replies nobody reads (204s, acknowledgements): the body is not parsed. */
  json?: boolean;
}

/** The one place the web app talks to the backend. Resolves to the parsed JSON
 *  reply and REJECTS with an ApiError on any non-2xx, so a 403 or 500 can never
 *  pass for success. A network failure rejects with fetch's own error. */
async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const method = opts.method ?? "GET";
  const headers: Record<string, string> = {};
  // On the server (SSR), forward the caller's session cookie to the backend so
  // protected routes authenticate. On the client, the browser sends it itself.
  if (typeof window === "undefined") {
    const { cookies } = await import("next/headers");
    const session = (await cookies()).get("bibliocapsa_session");
    if (session) headers["Cookie"] = `bibliocapsa_session=${session.value}`;
  }
  const init: RequestInit = { method, headers, credentials: "same-origin" };
  if (method === "GET") init.cache = "no-store";
  if (opts.form) {
    init.body = opts.form;
  } else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  const res = await fetch(`${BASE}${path}`, init);
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    let detail: string | null = null;
    try {
      const d = JSON.parse(body)?.detail;
      if (typeof d === "string") detail = d;
    } catch {}
    const fallback = typeof opts.fallback === "function" ? opts.fallback(res.status)
      : opts.fallback ?? (method === "GET" ? `${res.status}: ${path}` : `Request failed (${res.status})`);
    throw new ApiError(res.status, detail ?? fallback, detail, body);
  }
  return (opts.json === false ? undefined : await res.json()) as T;
}

/** For callers that deliberately tolerate a refusal: resolves to `fallback`
 *  when the server answers non-2xx. Anything else (network down, unreadable
 *  reply) still rejects. */
export function orDefault<T>(promise: Promise<T>, fallback: T): Promise<T> {
  return promise.catch(e => {
    if (e instanceof ApiError) return fallback;
    throw e;
  });
}

/** For fire-and-forget writes whose outcome the caller never looks at: resolves
 *  whatever happens, including a network failure. */
function bestEffort(promise: Promise<unknown>): Promise<void> {
  return promise.then(() => {}, () => {});
}

/** Fallback message that is just the status code ("500"). */
const statusCode = (status: number) => `${status}`;

const query = (p: Record<string, string | number | undefined>) => {
  const qs = new URLSearchParams(
    Object.entries(p).filter(([, v]) => v !== undefined).map(([k, v]) => [k, String(v)])
  ).toString();
  return qs ? `?${qs}` : "";
};

/** Cover URL at a grid-friendly width — the backend serves cached thumbnails
 *  via ?w= (grid cells render ~150-250 px; 300 covers 2x DPR). */
export function thumbUrl(url: string): string {
  return url + (url.includes("?") ? "&" : "?") + "w=300";
}

export function publicUrl(url: string | null | undefined): string | undefined {
  if (!url) return undefined;
  // Strip the host — proxy through Next.js so it works on any device
  return url.replace(/^https?:\/\/[^/]+/, "");
}

export const api = {
  health:       ()                  => request<HealthResponse>("/api/health"),
  books:        (p: Record<string, string|number|undefined> = {}) => request<PaginatedBooks>(`/api/books${query(p)}`),
  book:         (id: number)        => request<BookDetail>(`/api/books/${id}`),
  editCalibreBook: (id: number, fields: Record<string, unknown>) =>
    request<void>(`/api/calibre/books/${id}`, { method: "PUT", body: fields, fallback: "Could not save edit", json: false }),
  discardCalibreEdits: (id: number) =>
    bestEffort(request(`/api/calibre/books/${id}`, { method: "DELETE", json: false })),
  lookupMetadata: (title: string, author?: string) => {
    const qs = new URLSearchParams({ title, ...(author ? { author } : {}) }).toString();
    return orDefault(request<any[]>(`/api/calibre/lookup?${qs}`), []);
  },
  missingBooks: (field = "description", page = 1, pageSize = 50) =>
    orDefault(
      request<{ total: number; field: string; items: { id: number; title: string; author: string }[] }>(
        `/api/calibre/missing?field=${field}&page=${page}&page_size=${pageSize}`),
      { total: 0, field, items: [] },
    ),
  startEnrich: (force = false) =>
    request<any>(`/api/calibre/enrich${force ? "?force=true" : ""}`, { method: "POST", fallback: "Could not start" }),
  enrichStatus: () => orDefault(request<any>("/api/calibre/enrich/status"), null),
  cancelEnrich: () => bestEffort(request("/api/calibre/enrich/cancel", { method: "POST", json: false })),
  // Also called during SSR — the server-rendered sort menu reads this to hide
  // the mapped Date Read column.
  getReadingMap: () => request<ReadingMap>("/api/calibre/reading-map"),
  saveReadingMap: (body: { read?: string | null; progress?: string | null; date?: string | null }) =>
    bestEffort(request("/api/calibre/reading-map", { method: "PUT", body, json: false })),
  runReadingSync: () =>
    request<{ queued: number; books_with_progress: number }>("/api/calibre/reading-sync", { method: "POST", fallback: "Failed" }),
  setCommunityRating: (id: number, rating: number) =>
    bestEffort(request(`/api/calibre/community-rating/${id}`, { method: "POST", body: { rating }, json: false })),
  // Digital (Calibre) read/unread status — Bibliocapsa's own store (+ optional
  // write-back to a mapped Calibre column).
  setCalibreReadStatus: (id: number, body: { status: string | null; date_read?: string | null }) =>
    request<{ status: string | null; date_read: string | null }>(
      `/api/calibre/read-status/${id}`, { method: "PUT", body, fallback: "Failed" }),
  // Per-user read history (running list of finish dates; manual add/adjust/delete).
  readHistory: (source: string, id: number) => request<ReadHistoryEntry[]>(`/api/reading/history/${source}/${id}`),
  addReadDate: (source: string, id: number, date_read?: string | null) =>
    request<any>(`/api/reading/history/${source}/${id}`, { method: "POST", body: { date_read }, fallback: "Failed" }),
  editReadDate: (entryId: number, date_read: string | null) =>
    request<void>(`/api/reading/history/entry/${entryId}`, { method: "PUT", body: { date_read }, json: false }),
  deleteReadDate: (entryId: number) =>
    request<void>(`/api/reading/history/entry/${entryId}`, { method: "DELETE", json: false }),
  statsSummary: (days = 0) => request<any>(`/api/stats/summary${days ? `?days=${days}` : ""}`),
  bookStats: (id: number) => request<any>(`/api/stats/book/${id}`),
  getGoal: (year?: number) => request<ReadingGoal>(`/api/stats/goal${year ? `?year=${year}` : ""}`),
  setGoal: (year: number, target: number) =>
    request<ReadingGoal>("/api/stats/goal", { method: "PUT", body: { year, target } }),
  yearReview: (year?: number) => request<YearReview>(`/api/stats/year${year ? `?year=${year}` : ""}`),
  wishlist: () => request<WishlistItem[]>("/api/wishlist"),
  addWishlist: (item: { title: string; author?: string; isbn?: string; cover_url?: string; notes?: string; book_id?: number; book_source?: string }) =>
    request<{ id: number }>("/api/wishlist", { method: "POST", body: item }),
  removeWishlist: (id: number) => request<void>(`/api/wishlist/${id}`, { method: "DELETE", json: false }),
  wishlistContains: (bookId: number, bookSource = "calibre") =>
    request<{ bookmarked: boolean; id: number | null }>(`/api/wishlist/contains?book_id=${bookId}&book_source=${bookSource}`),
  // Saved views: a named bundle of filters + sort + layout, shared with the iOS
  // app. `config` is keyed by NAME (not Calibre ids) so both clients resolve it.
  savedViews: () => request<SavedView[]>("/api/views"),
  saveView: (name: string, config: SavedViewConfig) =>
    request<{ id: number; updated: boolean }>("/api/views", { method: "POST", body: { name, config }, fallback: "Could not save view" }),
  deleteView: (id: number) => request<void>(`/api/views/${id}`, { method: "DELETE", json: false }),

  // ── Shelves ──
  shelves: () => request<Shelf[]>("/api/shelves"),
  shelfBooks: (shelfId: number) => request<ShelfBook[]>(`/api/shelves/${shelfId}/books`),
  createShelf: (body: { name: string; is_smart: boolean; smart_rules?: Record<string, unknown> }) =>
    request<Shelf>("/api/shelves", { method: "POST", body, fallback: "Could not create shelf" }),
  deleteShelf: (shelfId: number) => request<void>(`/api/shelves/${shelfId}`, { method: "DELETE", json: false }),
  addToShelf: (shelfId: number, bookId: number, bookSource: string) =>
    request<void>(`/api/shelves/${shelfId}/books`, { method: "POST", body: { book_id: bookId, book_source: bookSource }, json: false }),
  previewShelf: (rules: any) =>
    orDefault(request<{ count: number }>("/api/shelves/preview", { method: "POST", body: { smart_rules: rules } }).then(d => d.count), 0),
  counts: () => request<NavCounts>("/api/counts"),
  search: (q: string, limit: number, offset: number) =>
    request<SearchResponse>(`/api/search?q=${encodeURIComponent(q)}&limit=${limit}&offset=${offset}`),

  // Also called during SSR — the server-rendered Sort control reads custom
  // date columns from here.
  customColumns: () => request<{ label: string; name: string; datatype: string; is_multiple: boolean }[]>("/api/calibre/custom-columns"),
  calibrePending: () =>
    request<{ count: number; books: number; items: any[]; uploads: any[] }>(
      "/api/calibre/pending", { fallback: status => `Could not load pending changes (${status})` }),
  uploadCalibreBook: (file: File) => {
    const fd = new FormData(); fd.append("file", file);
    return request<any>("/api/calibre/upload", { method: "POST", form: fd, fallback: "Upload failed" });
  },
  discardUpload: (id: number) => request<void>(`/api/calibre/uploads/${id}`, { method: "DELETE", json: false }),
  calibrePendingCount: () =>
    orDefault(request<{ count: number }>("/api/calibre/pending/count").then(d => d.count), 0),
  syncToCalibre: () =>
    request<{ synced: number; failed: any[]; remaining: number }>(
      "/api/calibre/sync", { method: "POST", body: { confirm: true }, fallback: "Sync failed" }),
  nativeBook:   (id: number)        => request<NativeBook>(`/api/native/books/${id}`),
  createNativeBook: (body: Record<string, unknown>) =>
    request<NativeBook>("/api/native/books", { method: "POST", body, fallback: "Could not add book" }),
  updateNativeBook: (id: number, body: NativeBookUpdate) =>
    request<NativeBook>(`/api/native/books/${id}`, { method: "PUT", body, fallback: statusCode }),
  uploadNativeCover: (id: number, file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return request<NativeBook>(`/api/native/books/${id}/cover`, { method: "POST", form: fd, fallback: statusCode });
  },
  deleteNativeCover: (id: number) =>
    request<NativeBook>(`/api/native/books/${id}/cover`, { method: "DELETE", fallback: statusCode }),
  deleteNativeBook: (id: number) =>
    request<void>(`/api/native/books/${id}`, { method: "DELETE", fallback: statusCode, json: false }),
  setCalibreOwnership: (id: number, body: { has_physical: boolean; physical_location?: string | null }) =>
    request<void>(`/api/goodreads/ownership/${id}`, { method: "PUT", body, fallback: statusCode, json: false }),
  regenerateNativeCover: (id: number) =>
    request<NativeBook>(`/api/native/books/${id}/cover/generate`, { method: "POST", fallback: statusCode }),
  // Bulk cover/metadata enrichment of physical books (admin).
  nativeEnrichStatus: () => request<NativeEnrichJob>("/api/native/books/enrich/status"),
  startNativeEnrich: (force: boolean) =>
    request<void>(`/api/native/books/enrich?force=${force}`, { method: "POST", json: false }),
  cancelNativeEnrich: () => request<void>("/api/native/books/enrich/cancel", { method: "POST", json: false }),
  authors:      (p: Record<string,string|number|undefined>={}) => request<Author[]>(`/api/authors${query(p)}`),
  series:       (p: Record<string,string|number|undefined>={}) => request<SeriesSummary[]>(`/api/series${query(p)}`),
  seriesNextIndex: (name: string) =>
    orDefault(request<{ next_index: number }>(`/api/series/next-index?name=${encodeURIComponent(name)}`).then(d => d.next_index), 1),
  tags:         (pageSize = 5000)   => request<TagDetail[]>(`/api/tags?page_size=${pageSize}`),
  publishers:   ()                  => request<{ name: string; book_count: number }[]>("/api/publishers"),

  // ── Settings (admin, except kindleInfo) ──
  kindleInfo:   ()                  => request<{ sender: string | null; configured: boolean }>("/api/settings/kindle-info"),
  settings: () => request<SettingsView>("/api/settings"),
  updateSettings: (patch: SettingsUpdate) =>
    request<SettingsView>("/api/settings", { method: "PUT", body: patch, fallback: "Save failed" }),
  testSmtp: (to: string) =>
    request<void>("/api/settings/smtp-test", { method: "POST", body: { to }, fallback: "Test failed", json: false }),
  // The check reports its own failures as { ok: false, detail }; a refused
  // request (e.g. 403) reads the same way to the caller.
  testCalibreServer: () =>
    request<{ ok: boolean; detail?: string }>("/api/settings/calibre-server-test", { method: "POST" })
      .catch((e): { ok: boolean; detail?: string } => {
        if (e instanceof ApiError) return { ok: false, detail: e.detail ?? "" };
        throw e;
      }),

  // ── Goodreads import (admin) ──
  importStatus: () => request<ImportStatus>("/api/goodreads/import/status"),
  importSummary: () => request<ImportSummary>("/api/goodreads/import/summary"),
  previewImportShelves: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<ImportShelfPreview>("/api/goodreads/preview-shelves", { method: "POST", form });
  },
  startImport: (file: File, physicalShelves: string[], autoEnrich: boolean) => {
    const form = new FormData();
    form.append("file", file);
    form.append("physical_shelves", physicalShelves.join(","));
    form.append("auto_enrich", String(autoEnrich));
    return request<void>("/api/goodreads/import", { method: "POST", form, json: false });
  },
  undoImport: () => request<ImportUndoResult>("/api/goodreads/import", { method: "DELETE" }),

  // ── Reading progress (browser reader ↔ KOReader sync) ──
  currentReading: () => request<CurrentlyReading[]>("/api/reading/current"),
  bookProgress: (id: number, format = "epub") =>
    orDefault(
      request<{
        browser: { cfi?: string; percentage?: number; ts?: number } | null;
        synced: { percentage?: number; progress?: string; device?: string; ts?: number } | null;
      }>(`/api/reading/book/${id}?format=${format}`),
      { browser: null, synced: null },
    ),
  saveBookProgress: (id: number, percentage: number, cfi?: string, ko_progress?: string, format = "epub") =>
    bestEffort(request(`/api/reading/book/${id}`, { method: "POST", body: { percentage, cfi, ko_progress, format }, json: false })),
  /** Clear progress: removes the book from Currently Reading / marks it unread. */
  clearBookProgress: (id: number) => request<void>(`/api/reading/book/${id}`, { method: "DELETE", json: false }),

  // ── Auth (client-side; browser carries the cookie) ──
  authStatus: () => request<{ setup_required: boolean }>("/api/auth/status"),
  login: (username: string, password: string) => {
    _me = null;  // a different user may sign in
    return request<CurrentUser>("/api/auth/login", { method: "POST", body: { username, password }, fallback: "Login failed" });
  },
  register: (body: { username: string; password: string; name?: string; email?: string; role?: string; genres?: string[]; setup_token?: string }) =>
    request<CurrentUser>("/api/auth/register", { method: "POST", body, fallback: "Registration failed" }),
  logout: async (): Promise<void> => {
    _me = null;
    // Whatever the server answers, the local session state is dropped below.
    await orDefault(request<void>("/api/auth/logout", { method: "POST", json: false }), undefined);
    // Drop anything the service worker cached for this account.
    try { navigator.serviceWorker?.controller?.postMessage("purge"); } catch {}
    try { (await caches.keys()).forEach(k => caches.delete(k)); } catch {}
  },
  updateMe: (body: { kindle_email?: string }) =>
    request<CurrentUser>("/api/auth/me", { method: "PUT", body, fallback: "Could not save" }),
  savePreferences: (body: { theme?: string; font?: string }) =>
    bestEffort(request("/api/auth/preferences", { method: "PUT", body, json: false })),
  sendToKindle: (id: number) =>
    request<{ sent_to: string; format: string }>(`/api/books/${id}/send-to-kindle`, { method: "POST", fallback: "Send failed" }),
  // Deduped: many components (Sidebar, ThemePicker, per-book admin controls…)
  // call me() on mount — 5+ identical requests per page view. Share one in-flight
  // promise + a short-lived result so a page costs a single /api/auth/me.
  me:     (): Promise<CurrentUser | null> => {
    // Browser only. The cache is module state, which on the server is shared by
    // every request — it must never hold a user there.
    if (typeof window === "undefined") return Promise.resolve(null);
    const now = Date.now();
    if (_me && now - _me.ts < 30_000) return _me.p;
    // Signed out (non-2xx) is a cacheable answer; a network failure is not.
    const p = orDefault<CurrentUser | null>(request<CurrentUser>("/api/auth/me"), null)
      .catch(() => { _me = null; return null; });
    _me = { p, ts: now };
    return p;
  },
  users: () => request<Account[]>("/api/auth/users"),
  loans: (activeOnly = true) => orDefault(request<Loan[]>(`/api/lending?active_only=${activeOnly}`), []),
  createLoan: (body: { book_id: number; book_source: string; borrower_name: string; borrower_email?: string; due_date?: string; notes?: string }) =>
    request<Loan>("/api/lending", { method: "POST", body, fallback: "Could not create loan" }),
  updateLoan: (id: number, body: { due_date?: string; returned_date?: string; notes?: string }) =>
    request<Loan>(`/api/lending/${id}`, { method: "PUT", body, fallback: "Could not update loan" }),
  setUserAccess: (userId: number, genres: string[]) =>
    request<{ genres: string[] }>(`/api/auth/users/${userId}/access`, { method: "PUT", body: { genres }, fallback: "Could not update access" }),
  adminResetPassword: (userId: number, new_password: string) =>
    request<void>(`/api/auth/users/${userId}/password`, { method: "POST", body: { new_password }, fallback: "Could not reset password", json: false }),
  deleteUser: (userId: number) =>
    request<void>(`/api/auth/users/${userId}`, { method: "DELETE", fallback: "Could not delete account", json: false }),
  changePassword: (new_password: string, current_password?: string) =>
    request<void>("/api/auth/password", { method: "POST", body: { new_password, current_password }, fallback: "Could not change password", json: false }),
};
