// The fetcher orval's generated hooks call into (orval.config.ts's
// `override.mutator`) -- the only hand-written HTTP call in the frontend.

/** The `{"error": {"code", "params"}}` envelope every Portal endpoint answers errors with. */
export interface PortalErrorBody {
  error: {
    code: string;
    params: Record<string, unknown>;
  };
}

/** A failed Portal API call, carrying the machine-readable error code i18n resolves. */
export class PortalApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly params: Record<string, unknown>;

  constructor(status: number, code: string, params: Record<string, unknown>) {
    super(`Portal API error ${status}: ${code}`);
    this.name = "PortalApiError";
    this.status = status;
    this.code = code;
    this.params = params;
  }
}

const CSRF_HEADER_NAME = "X-Requested-With";
const CSRF_HEADER_VALUE = "PalmimoPortal/2";
const SESSION_KEY = "palmimo.session";
const SESSION_HEADER = "X-Palmimo-Session";
const STATE_CHANGING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
// HTML and SVG stay excluded because blob URLs can open in the Portal origin and read the localStorage session token.
const BLOB_CONTENT_TYPES = new Set([
  "application/octet-stream", "application/x-ndjson", "image/png", "image/jpeg", "image/gif", "image/webp",
]);
const SESSION_ISSUERS = new Set(["/api/v1/auth/login", "/api/v1/auth/change-password"]);
const DOWNLOAD_URL_LIFETIME_MS = 30_000;

let fallbackSession: { token: string | null; stored: string | null | undefined } | undefined;

function readStoredSession(): string | null | undefined {
  try {
    return window.localStorage.getItem(SESSION_KEY);
  } catch {
    return undefined;
  }
}

function readSessionToken(): string | null {
  const stored = readStoredSession();
  if (fallbackSession && (stored === undefined || stored === fallbackSession.stored)) {
    return fallbackSession.token;
  }
  fallbackSession = undefined;
  return stored ?? null;
}

function storeSessionToken(token: string | null): void {
  try {
    const storage = window.localStorage;
    if (token === null) storage.removeItem(SESSION_KEY);
    else storage.setItem(SESSION_KEY, token);
    fallbackSession = readStoredSession() === undefined ? { token, stored: undefined } : undefined;
  } catch {
    // A later write from another tab supersedes the in-memory fallback.
    fallbackSession = { token, stored: readStoredSession() };
  }
}

function isPortalErrorBody(value: unknown): value is PortalErrorBody {
  if (typeof value !== "object" || value === null || !("error" in value)) {
    return false;
  }
  const error = (value as { error: unknown }).error;
  return typeof error === "object" && error !== null && "code" in error;
}

/**
 * orval's fetch-client mutator: called with a request's URL and `RequestInit`,
 * returns the parsed response body. Adds the two things every Portal request
 * needs (per palmimo-portal-technical.md's CSRF / session sections) and
 * translates a non-2xx response into a typed {@link PortalApiError} instead of
 * letting callers deal with `Response` objects and the raw error envelope.
 */
export async function customFetch<T>(url: string, options: RequestInit = {}): Promise<T> {
  const method = (options.method ?? "GET").toUpperCase();
  const headers = new Headers(options.headers);
  headers.set("Accept", "application/json");
  // A FormData body must keep the Content-Type fetch derives itself: the
  // multipart boundary lives in that header, and a hand-set value drops it.
  if (options.body !== undefined && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (STATE_CHANGING_METHODS.has(method)) {
    // A cross-site form submission cannot attach a custom header, so this
    // is what CSRFMiddleware (palmimo_portal/app.py) checks for.
    headers.set(CSRF_HEADER_NAME, CSRF_HEADER_VALUE);
  }
  if (url.startsWith("/api/")) {
    const sessionToken = readSessionToken();
    if (sessionToken) headers.set(SESSION_HEADER, sessionToken);
  }
  const sentSession = headers.get(SESSION_HEADER);
  const clearSentSession = () => {
    if (readSessionToken() === sentSession) storeSessionToken(null);
  };

  const response = await fetch(url, {
    ...options,
    method,
    headers,
    // The session cookie is HttpOnly + SameSite=Strict; same-origin requests
    // send it automatically, but the dev server proxies /api to a different
    // origin (see vite.config.ts), so this is required there too.
    credentials: "include",
  }).finally(() => {
    if (method === "POST" && url === "/api/v1/auth/logout") clearSentSession();
  });
  if (response.ok && method === "POST" && url === "/api/v1/auth/reset") clearSentSession();

  const contentType = response.headers.get("content-type") ?? "";
  const mediaType = contentType.split(";", 1)[0].trim().toLowerCase();
  if (response.ok && BLOB_CONTENT_TYPES.has(mediaType)) {
    return (await response.blob()) as T;
  }
  const body: unknown = contentType.includes("application/json") ? await response.json() : await response.text();

  if (!response.ok) {
    if (isPortalErrorBody(body)) {
      throw new PortalApiError(response.status, body.error.code, body.error.params);
    }
    throw new PortalApiError(response.status, "http_error", { detail: body });
  }

  if (method === "POST" && SESSION_ISSUERS.has(url) && typeof body === "object" && body !== null
    && "session_token" in body && typeof body.session_token === "string") {
    storeSessionToken(body.session_token);
  }

  return body as T;
}

export async function downloadFile(url: string, filename: string, signal?: AbortSignal): Promise<void> {
  let blob: Blob;
  try {
    blob = await customFetch<Blob>(url, { signal });
  } catch (error) {
    if (signal?.aborted) return;
    throw error;
  }
  if (signal?.aborted) return;

  const objectUrl = URL.createObjectURL(blob.slice(0, blob.size, "application/octet-stream"));
  const link = document.createElement("a");
  link.href = objectUrl;
  link.download = filename;
  try {
    link.click();
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), DOWNLOAD_URL_LIFETIME_MS);
  }
}

export default customFetch;
