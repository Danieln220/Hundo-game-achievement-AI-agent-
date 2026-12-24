import type {
  AskResult,
  ChartSpec,
  LibraryData,
  LibGameFull,
  CardPage,
  SessionResponse,
  SessionStatus,
  Turn,
} from "./types";
import { hiddenAppids } from "./hidden";

// Strip any trailing slash so `BASE + "/session"` never becomes "…//session"
// (a double slash 404s on FastAPI).
const BASE = ((import.meta.env.VITE_API_URL as string) || "http://localhost:8000").trim().replace(/\/+$/, "");

// ── Verified identity (23.4b) ───────────────────────────────────────────────
// Steam OpenID bounces back with a SIGNED token for the id it verified. We keep
// it per profile and send it as X-Hundo-Auth; the server gates MEMORY on it, so
// a stranger who types your (public) SteamID can't read, poison or wipe it.
// A token, not a cookie: the app and the API are different sites, so a cookie
// would be third-party — blocked by default in Safari, increasingly in Chrome.
const authKey = (steamId: string) => `hundo_auth_${steamId}`;

export function saveAuthToken(steamId: string, token: string): void {
  try { localStorage.setItem(authKey(steamId), token); } catch { /* private mode */ }
}

export function authToken(steamId?: string | null): string {
  if (!steamId) return "";
  try { return localStorage.getItem(authKey(steamId)) || ""; } catch { return ""; }
}

export const isVerified = (steamId?: string | null) => !!authToken(steamId);

function authHeaders(steamId?: string | null): Record<string, string> {
  const t = authToken(steamId);
  return t ? { "X-Hundo-Auth": t } : {};
}

// Error that keeps the HTTP status, so callers can tell "server said no"
// (404 profile, 429 rate limit) apart from "server isn't up yet".
export class ApiError extends Error {
  status?: number;
  constructor(message: string, status?: number) {
    super(message);
    this.status = status;
  }
}

// True for failures that look like the free-tier host waking from idle: a
// network-level fetch rejection (browsers throw TypeError — the raw "Failed to
// fetch") or the edge's 502/503/504 while the server boots. These are worth
// retrying quietly instead of surfacing a scary error.
export const isWaking = (e: unknown): boolean =>
  e instanceof TypeError ||
  (e instanceof ApiError && [502, 503, 504].includes(e.status ?? 0));

// 24.4: Steam says this profile hides its games. /session answers 403 up front; a
// build that only finds out later fails with the server's PRIVATE_PROFILE_MSG
// (data_layer/snapshot.py), which starts with this text — keep the two in sync.
const PRIVATE_PREFIX = "This Steam profile is private";
export const isPrivateProfile = (e: unknown): boolean =>
  (e instanceof ApiError && e.status === 403) ||
  (typeof e === "string" ? e : e instanceof Error ? e.message : "").startsWith(PRIVATE_PREFIX);

// Retry schedule while the free-tier host boots (~85s total), then give up.
const WAKE_DELAYS_MS = [3000, 5000, 8000, 10000, 10000, 10000, 10000, 10000, 10000, 10000];
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

// Run `fn`, riding out a cold start. A browser TypeError is ALSO what a genuinely
// dropped connection looks like, so before claiming "waking up" we probe /health
// once: if the server answers, the failure was real and is surfaced immediately
// instead of being retried for 85 seconds behind a misleading message (23.5d).
// `onWaking(true|false)` drives the caller's "waking the server" UI.
export async function withWake<T>(
  fn: () => Promise<T>,
  onWaking?: (waking: boolean) => void,
  isCancelled?: () => boolean,
): Promise<T | undefined> {
  for (let attempt = 0; ; attempt++) {
    try {
      const out = await fn();
      onWaking?.(false);
      return out;
    } catch (e) {
      if (e instanceof DOMException && e.name === "AbortError") throw e;
      let waking = isWaking(e);
      if (waking && e instanceof TypeError) {
        // The server answering /health means the network is fine → real error.
        waking = await health().then(() => false).catch(() => true);
      }
      if (!waking || attempt >= WAKE_DELAYS_MS.length) {
        onWaking?.(false);
        if (waking) {
          throw new ApiError(
            "The server is taking unusually long to wake up — wait a minute and try again.",
          );
        }
        throw e;
      }
      onWaking?.(true);
      await sleep(WAKE_DELAYS_MS[attempt]);
      if (isCancelled?.()) return undefined;
    }
  }
}

// Turn a failed Response into an ApiError carrying the server's own message.
// The backend always sends a readable string `detail` (429 "Rate limit reached
// (15 per min). Try again in ~42s.", 404 unknown profile, 400 bad input), so a
// bare "Request failed (429)" is always a regression — the streaming path used
// to do exactly that (23.5b).
export async function apiError(res: Response): Promise<ApiError> {
  let detail = `Request failed (${res.status})`;
  try {
    const j = await res.json();
    if (typeof j?.detail === "string") detail = j.detail;
  } catch {
    /* non-JSON error body */
  }
  const retry = res.headers.get("retry-after");
  if (res.status === 429 && retry && !detail.includes(retry)) {
    detail += ` (retry in ${retry}s)`;
  }
  return new ApiError(detail, res.status);
}

async function post<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  const sid = (body as { steam_id?: string } | null)?.steam_id;
  const res = await fetch(BASE + path, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders(sid) },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok) throw await apiError(res);
  return res.json() as Promise<T>;
}

async function get<T>(path: string): Promise<T> {
  const sid = new URLSearchParams(path.split("?")[1] || "").get("steam_id");
  const res = await fetch(BASE + path, { headers: authHeaders(sid) });
  if (!res.ok) throw await apiError(res);
  return res.json() as Promise<T>;
}

// Cheap liveness probe — used to warm/await the free-tier server. The Steam
// sign-in is a full-page navigation to the API, so a sleeping server would show
// Render's own error page; we only navigate once /health answers.
export const health = () => get<{ status: string; demo?: boolean }>("/health");

// The public demo profile is addressed by this alias only — the API maps it to a
// real SteamID server-side, so the underlying account never reaches the browser.
export const DEMO_PROFILE = "demo";

// Returns a ready summary immediately if the snapshot exists, else {status:"building"}.
export const session = (profile: string) =>
  post<SessionResponse>("/session", { profile });

// Poll while a snapshot builds (Step 15.4): building (+progress) | ready (+summary) | failed.
export const sessionStatus = (steamId: string) =>
  get<SessionStatus>(`/session/status?steam_id=${encodeURIComponent(steamId)}`);

// Force a rebuild of an existing snapshot (23.3b). The current snapshot keeps
// serving while the new one builds, so the UI never goes empty.
export const refreshSession = (steamId: string) =>
  post<{ status: "refreshing" | "already_building"; steam_id: string }>(
    "/session/refresh",
    { steam_id: steamId },
  );

// "Sign in through Steam" (OpenID) — top-level navigation to the backend, which
// redirects to Steam and bounces back to the app with ?steam_id=.
export const steamLoginUrl = () => `${BASE}/auth/steam/login`;

// Full trophy-case dataset for a built profile (Step 17).
export const getLibrary = (steamId: string) =>
  get<LibraryData>(`/library?steam_id=${encodeURIComponent(steamId)}`);

// One page of trophy-case cards, filtered + sorted server-side (24.7b).
export interface CardQuery {
  tier: string; show: string; sort: string; q: string; appid: number | null; offset: number; limit: number;
}
export const getLibraryCards = (steamId: string, cq: CardQuery) => {
  const p = new URLSearchParams({ steam_id: steamId, tier: cq.tier, show: cq.show, sort: cq.sort,
    q: cq.q, offset: String(cq.offset), limit: String(cq.limit) });
  if (cq.appid != null) p.set("appid", String(cq.appid));
  return get<CardPage>(`/library/cards?${p}`);
};

// One game's totals + all its achievements (the game drill-down).
export const getLibraryGame = (steamId: string, appid: number) =>
  get<LibGameFull>(`/library/game?steam_id=${encodeURIComponent(steamId)}&appid=${appid}`);

// Currently most-played Steam games the user does NOT own (discovery).
// The landing page's hero plan, computed from the demo library (17.12).
export interface DemoPlanItem { name: string; desc: string; pct: number | null; hidden: boolean }
export interface DemoPlan {
  game: string; unlocked: number; total: number; pct: number; left: number;
  locked: DemoPlanItem[]; meta: DemoPlanItem | null; built_at?: number | null;
}
export const demoPlan = () => get<DemoPlan>("/demo/plan");

// 24.9: feedback form + soft waitlist.
export type FeedbackPage = "landing" | "plan" | "case";
export const sendFeedback = (f: { message: string; would_pay: string | null; email: string | null;
                                  steam_id: string | null; page: FeedbackPage }) =>
  post<{ ok: boolean }>("/feedback", f);

export const getPopular = (steamId: string) =>
  get<{ games: { appid: number; name: string }[] }>(`/popular?steam_id=${encodeURIComponent(steamId)}`);

// Cross-session memory (Tier 2): what the agent remembers + a clear control.
export const getMemory = (steamId: string) =>
  get<{ memory: string; verified?: boolean }>(`/memory?steam_id=${encodeURIComponent(steamId)}`);

export async function clearMemory(steamId: string): Promise<void> {
  const res = await fetch(`${BASE}/memory?steam_id=${encodeURIComponent(steamId)}`, {
    method: "DELETE",
    headers: authHeaders(steamId),
  });
  if (!res.ok) throw await apiError(res);
}

export const ask = (question: string, steam_id: string, history: Turn[]) =>
  post<AskResult>("/ask", { question, steam_id, history, with_insight: true, hidden: hiddenAppids(steam_id) });

// 24.18: anonymous "servers shut down" vote for a game in this library. Best-effort —
// hiding works locally whether or not this lands.
export const reportDead = (steam_id: string, appid: number) =>
  post<{ ok: boolean }>("/report/dead", { steam_id, appid }).catch(() => undefined);

export const chart = (result: AskResult, signal?: AbortSignal) =>
  post<{ chart_spec: ChartSpec | null; chart_url: string | null }>("/chart", { result }, signal);

// Streaming ask: reads the SSE stream from a POST (EventSource is GET-only, so we
// parse the text/event-stream manually). Calls onProgress(node) as nodes fire,
// returns the final AskResult. Pass an AbortSignal to cancel (the client stops
// reading; the agent still finishes server-side — true server cancel is future work).
export async function askStream(
  question: string,
  steam_id: string,
  history: Turn[],
  onProgress: (node: string) => void,
  signal?: AbortSignal,
  onToken?: (text: string) => void
): Promise<AskResult> {
  const res = await fetch(BASE + "/ask/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders(steam_id) },
    body: JSON.stringify({ question, steam_id, history, with_insight: true, hidden: hiddenAppids(steam_id) }),
    signal,
  });
  // Keep the server's message (429 detail, 404, 400) instead of a bare status —
  // this path used to throw "Stream failed (429)" and lose it (23.5b).
  if (!res.ok) throw await apiError(res);
  if (!res.body) throw new ApiError("The server sent an empty response.", res.status);

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let result: AskResult = {};
  let gotResult = false;

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    // SSE frames are separated by a blank line.
    const frames = buffer.split("\n\n");
    buffer = frames.pop() ?? "";
    for (const frame of frames) {
      let event = "message";
      let data = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        // Per the SSE spec, multiple data: lines in one frame join with "\n"
        // (concatenating them corrupts any payload that spans lines).
        else if (line.startsWith("data:")) data += (data ? "\n" : "") + line.slice(5).trim();
      }
      if (!data) continue;
      // One malformed frame must not kill a stream whose answer is otherwise
      // fine — skip it and keep reading (23.5f).
      let parsed: { node?: string; text?: string } & AskResult;
      try {
        parsed = JSON.parse(data);
      } catch {
        continue;
      }
      if (event === "progress") onProgress(parsed.node ?? "");
      else if (event === "token") onToken?.(parsed.text ?? "");
      else if (event === "result") {
        result = parsed;
        gotResult = true;
      }
    }
  }
  // A stream that ends without a `result` event produced NOTHING. Returning {}
  // here used to add a blank assistant turn with no Retry button, which then fed
  // the agent an empty answer as context on the next question (23.5b).
  if (!gotResult) {
    throw new ApiError("The answer didn't come through — please try again.");
  }
  return result;
}

// Resolve a chart_url for <img>. In prod the backend returns an ABSOLUTE Supabase
// URL (use as-is); in local dev it's a relative /charts/x.png (prefix the API origin).
export const assetUrl = (url: string) =>
  /^https?:\/\//.test(url) ? url : BASE + url;
