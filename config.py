"""Central config. Reads secrets from environment variables via os.environ
so the SAME code works on Streamlit Cloud now and Render later — no
platform-specific secrets API in the code."""
import os

# Use the OS trust store for SSL (fixes cert errors on some Windows machines).
# Wrapped so a missing/incompatible truststore never breaks Linux deploys.
try:
    import truststore
    truststore.inject_into_ssl()
except Exception:
    pass

from dotenv import load_dotenv

load_dotenv()  # loads .env locally; on a platform the env vars are injected

STEAM_API_KEY = os.environ.get("STEAM_API_KEY", "")
STEAM_ID = os.environ.get("STEAM_ID", "")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")  # web search for how-to guides
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL_PRO   = os.environ.get("DEEPSEEK_MODEL_PRO",   "deepseek-v4-pro")    # write_code, finalize, roadmap
DEEPSEEK_MODEL_FLASH = os.environ.get("DEEPSEEK_MODEL_FLASH", "deepseek-v4-flash")  # planner, router, validate

# Comma-separated allowed origins for the FastAPI backend (React phase).
# Default "*" for local dev; tighten to the frontend's domain in production.
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",") if o.strip()]

# Steam OpenID sign-in (convenience). PUBLIC_API_URL is this API's own public base
# (used for the OpenID return_to/realm — required because behind a proxy FastAPI
# otherwise sees http). FRONTEND_URL is where we send the user back after login.
# Which request header carries the real client IP (rate limits key on it).
# Render: X-Forwarded-For (its edge REPLACES the client's copy). Behind a
# Cloudflare Tunnel set CF-Connecting-IP: there X-Forwarded-For keeps whatever
# the client sent as the first hop, so trusting it lets anyone pick their IP.
CLIENT_IP_HEADER = os.environ.get("CLIENT_IP_HEADER", "x-forwarded-for").strip().lower()
PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "http://localhost:8000").rstrip("/")
FRONTEND_URL = (
    os.environ.get("FRONTEND_URL")
    or (CORS_ORIGINS[0] if CORS_ORIGINS and CORS_ORIGINS[0] != "*" else "http://localhost:5173")
).rstrip("/")

MAX_RETRIES = 3            # bound the self-correction loop (total code attempts)
# Hard timeout for sandboxed code. Env-overridable: on a throttled host (e.g.
# Render free tier = 0.1 CPU) matplotlib chart rendering can exceed 10s — bump
# EXEC_TIMEOUT_SECONDS there so charts/audit don't silently time out.
EXEC_TIMEOUT_SECONDS = int(os.environ.get("EXEC_TIMEOUT_SECONDS", "10"))
# Virtual-address-space (RLIMIT_AS) cap for sandboxed code (POSIX only; no-op on
# Windows). This is VIRTUAL memory, not RSS — pandas/numpy/matplotlib reserve large
# virtual arenas they never physically use, so a too-low value spuriously
# MemoryErrors on Linux even with tiny data. 2 GB virtual ≠ 2 GB RAM. Env-overridable.
EXEC_MEMORY_MB = int(os.environ.get("EXEC_MEMORY_MB", "2048"))
EXEC_MAX_OUTPUT_CHARS = 20000  # truncate sandbox result so a huge dump can't flood the UI
LLM_TIMEOUT_SECONDS = 60   # per-call timeout for the LLM client

# ── LLM cost floor (Step 19.4) ────────────────────────────────────────────────
# Global max_tokens ceiling for every LLM call — nothing bounded a runaway
# response before (22.6). Cheap call sites pass smaller explicit values.
LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "4096"))
# Redis-backed answer cache for /ask: identical question + same user + same
# snapshot build + same memory → serve the stored result, zero LLM cost.
# 0 disables. Keyed on the snapshot's build marker, so a rebuild invalidates
# naturally without any explicit flush.
ANSWER_CACHE_TTL_SECONDS = int(os.environ.get("ANSWER_CACHE_TTL_SECONDS", "21600"))  # 6h
# Base dir; each user gets a <steam_id>/ subdir. Env-overridable (absolute path) so an isolated
# test run never touches data/snapshot — child processes inherit it.
SNAPSHOT_DIR = os.environ.get("SNAPSHOT_DIR", "data/snapshot")

# Disposable charts: generated PNGs are regenerable from the snapshot, so the API
# sweeps data/charts/ to keep it from growing unbounded (one file per question).
# Deletes files older than the TTL, then caps the dir to the newest N files.
CHART_TTL_HOURS = float(os.environ.get("CHART_TTL_HOURS", "6"))
CHART_MAX_FILES = int(os.environ.get("CHART_MAX_FILES", "50"))

# ── Object storage (Step 15.2) ────────────────────────────────────────────────
# Charts + snapshot blobs go to Supabase Storage when BOTH of these are set;
# otherwise everything stays on the local filesystem exactly as before (dev loop
# + eval untouched). Driven over the Supabase Storage REST API — no new dep.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
SUPABASE_BUCKET_CHARTS = os.environ.get("SUPABASE_BUCKET_CHARTS", "hundo-charts")        # public
SUPABASE_BUCKET_SNAPSHOTS = os.environ.get("SUPABASE_BUCKET_SNAPSHOTS", "hundo-snapshots")  # private
USE_SUPABASE_STORAGE = bool(SUPABASE_URL and SUPABASE_SERVICE_KEY)

# Lean Postgres (Step 15.5) — identity + snapshot metadata + usage log. Reuses the
# same Supabase project/creds via its PostgREST API (no DB driver dep). No-op when
# unset; best-effort writes never block a request. Tables: steam_user, snapshot,
# query_log (create once via Supabase SQL editor — see DEPLOY.md). NO auth/accounts.
USE_DB = bool(SUPABASE_URL and SUPABASE_SERVICE_KEY)

# ── Redis (Upstash) — rate-limit + snapshot build-lock (Step 15.3) ────────────
# Used when BOTH are set; otherwise an in-memory fallback runs (fine for single-
# process dev). Driven over Upstash's REST API with `requests` — no new dep.
UPSTASH_REDIS_REST_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
USE_REDIS = bool(UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN)

# Public DEMO profile (20.0a): lets a visitor with no Steam account use the REAL
# app. The browser only ever sees the alias "demo" — the API maps it to this id
# and returns a generic name/avatar, so the underlying account stays anonymous.
# Empty → the demo button is simply unavailable.
DEMO_STEAM_ID = os.environ.get("DEMO_STEAM_ID", "")
DEMO_ALIAS = "demo"
DEMO_DISPLAY_NAME = os.environ.get("DEMO_DISPLAY_NAME", "Demo Collector")
# Agent questions/day across ALL demo visitors. Cached + fast-path answers are
# free and don't count. 0 disables the demo's question limit entirely.
DEMO_ASK_PER_DAY = int(os.environ.get("DEMO_ASK_PER_DAY", "30"))

# 24.3: the most ALL users together may spend on agent questions per UTC day.
# Fast-path, cached and shared-guide answers cost nothing and are never capped.
# 0 disables. Spend is estimated from each run's token usage at LLM_PRICE_PER_M.
LLM_DAILY_BUDGET_USD = float(os.environ.get("LLM_DAILY_BUDGET_USD", "1.5"))
# USD per 1M tokens: (input cache miss, input cache hit, output) — deepseek-v4-pro
# PEAK rates (api-docs.deepseek.com, 2026-12-15) for EVERY token, so the estimate
# runs high (Flash is ~3x cheaper, off-peak half). Re-check when DeepSeek reprices.
LLM_PRICE_PER_M = (1.32, 0.044, 3.96)
# Discord webhook: daily funnel report (eval/funnel.py) + a ping per /feedback. Empty = off.
FUNNEL_WEBHOOK_URL = os.environ.get("FUNNEL_WEBHOOK_URL", "").strip()

# Secret that signs the identity token issued after a verified Steam OpenID
# sign-in (23.4b). Falls back to a key we already have so no new env var is
# required; when NOTHING is set, memory degrades to read-only (never silently
# trusts an unverified caller). A signed TOKEN, not a cookie: the frontend and
# API are different sites, so a cookie would be third-party — blocked by default
# in Safari and increasingly in Chrome.
AUTH_SECRET = (os.environ.get("AUTH_SECRET", "")
               or os.environ.get("SUPABASE_SERVICE_KEY", "")
               or "")
AUTH_TOKEN_TTL_DAYS = float(os.environ.get("AUTH_TOKEN_TTL_DAYS", "30"))

# Which engine builds a roadmap for an OWNED, explicitly-named game (23.6a):
#   "deterministic" — pure pandas over the snapshot (default: ~1s, cannot fail
#                     into a code-gen error, cannot hallucinate an achievement)
#   "codegen"       — the original path: a Pro call writes pandas, the sandbox
#                     runs it. Kept live so the code-writing agent can still be
#                     demoed, and so eval/roadmap_check.py can A/B the two.
# Library-wide ("roadmap for my library") always uses code-gen — it's open-ended.
ROADMAP_ENGINE = os.environ.get("ROADMAP_ENGINE", "deterministic").strip().lower()

# Per-IP rate limits (requests per window). All env-overridable.
RATE_LIMIT_ASK_PER_MIN = int(os.environ.get("RATE_LIMIT_ASK_PER_MIN", "15"))
RATE_LIMIT_ASK_PER_DAY = int(os.environ.get("RATE_LIMIT_ASK_PER_DAY", "150"))
RATE_LIMIT_SESSION_PER_MIN = int(os.environ.get("RATE_LIMIT_SESSION_PER_MIN", "10"))
# /chart = one Pro call + a sandbox spawn on a client-supplied result → metered.
RATE_LIMIT_CHART_PER_MIN = int(os.environ.get("RATE_LIMIT_CHART_PER_MIN", "10"))
RATE_LIMIT_CHART_PER_DAY = int(os.environ.get("RATE_LIMIT_CHART_PER_DAY", "100"))
# /library, /popular, /memory — no LLM, but Steam/storage/DB work per call.
RATE_LIMIT_READ_PER_MIN = int(os.environ.get("RATE_LIMIT_READ_PER_MIN", "30"))
# /session/status is polled every ~1.5s during a build (= 40/min for one tab).
RATE_LIMIT_STATUS_PER_MIN = int(os.environ.get("RATE_LIMIT_STATUS_PER_MIN", "90"))

# Request-size caps for /ask (23.2e). Over-long questions are rejected; history is
# TRIMMED (not rejected) to the last N turns with each answer clipped — follow-ups
# only need the gist, and a 45-line roadmap re-sent every turn is pure token cost.
MAX_QUESTION_CHARS = int(os.environ.get("MAX_QUESTION_CHARS", "1000"))
MAX_HISTORY_TURNS = int(os.environ.get("MAX_HISTORY_TURNS", "6"))
MAX_HISTORY_ANSWER_CHARS = int(os.environ.get("MAX_HISTORY_ANSWER_CHARS", "600"))

# Snapshot build-lock TTL (seconds). SHORT + heartbeat (Step 15.6): the builder
# refreshes the lock every progress tick, so a live build keeps it; a DEAD build
# (killed/redeployed mid-flight) lets it expire within this window so a new build
# can take over — instead of a waiter sitting at 0/0 for the old 600s.
SNAPSHOT_LOCK_TTL = int(os.environ.get("SNAPSHOT_LOCK_TTL", "90"))
# Max time a concurrent caller waits for another worker's in-flight build before
# giving up and rebuilding itself (safety cap; normally exits as soon as the lock
# clears). Longer than any real build.
SNAPSHOT_WAIT_MAX = int(os.environ.get("SNAPSHOT_WAIT_MAX", "900"))

# Snapshot cache GC (Step 15.6): per-user snapshots not rebuilt in this many days
# are swept (blobs + DB row + local cache); they regenerate on the user's next
# visit. Identity (steam_user) + usage (query_log) are kept. Needs the DB (uses
# snapshot.built_at), so cleanup is skipped when USE_DB is false.
SNAPSHOT_TTL_DAYS = float(os.environ.get("SNAPSHOT_TTL_DAYS", "30"))


def missing_secrets() -> list[str]:
    """Return the names of required secrets that are not set.

    Call at startup (or before a run/build) to fail with a clear message
    instead of a cryptic error deep inside a request."""
    missing = []
    if not STEAM_API_KEY:
        missing.append("STEAM_API_KEY")
    if not LLM_API_KEY:
        missing.append("LLM_API_KEY")
    if not TAVILY_API_KEY:
        missing.append("TAVILY_API_KEY")  # how-to + time-to-complete degrade badly without it
    return missing


# LangSmith tracing — OPT-IN only. Set HUNDO_TRACING=true (and a LANGSMITH_API_KEY)
# to enable. Off by default so multi-user prod doesn't ship user data to LangSmith
# or burn quota. Must be set before langgraph/langchain are imported.
LANGSMITH_API_KEY = os.environ.get("LANGSMITH_API_KEY", "")
_tracing_on = (
    os.environ.get("HUNDO_TRACING", "false").lower() == "true"
    and bool(LANGSMITH_API_KEY)
)
os.environ["LANGSMITH_TRACING"]    = "true" if _tracing_on else "false"
os.environ["LANGCHAIN_TRACING_V2"] = "true" if _tracing_on else "false"
os.environ.setdefault("LANGCHAIN_PROJECT", "hundo")
