"""Offline checks for the 23.2 API guards (no network/LLM): rate-limit coverage,
steam_id validation, question/history caps, /chart payload bound.
Run: PYTHONPATH=. python eval/api_guard_check.py"""
import hashlib, os, sys, time
# In-memory cache, fresh per run. Set EMPTY rather than popped: config.py calls
# load_dotenv(), which re-adds a MISSING var from .env (so a pop silently ran this
# suite against production Upstash) but never overrides one that exists.
os.environ["UPSTASH_REDIS_REST_URL"] = ""
os.environ.update(RATE_LIMIT_READ_PER_MIN="3", RATE_LIMIT_CHART_PER_MIN="2",
                  RATE_LIMIT_STATUS_PER_MIN="3")
from fastapi.testclient import TestClient
import api.main as m

# Rate-limit counters are keyed by client IP and (with Redis configured) SURVIVE
# between runs — so each REQUEST gets its own fresh IP, except where a test is
# deliberately hammering one (those hold an IP via ip() once). Without this the
# second run inside the same minute starts already over the limit.
_RUN, _N = os.urandom(2).hex(), [0]
def ip() -> str:
    _N[0] += 1
    return f"10.{int(_RUN[:2], 16)}.{_N[0] // 250 + int(_RUN[2:], 16) % 5}.{_N[0] % 250 + 1}"

c = TestClient(m.app)
# This suite runs with the DB on: query_log writes (incl. 24.5's background
# session rows) are CAPTURED here, never sent to the real table.
_logged = []
m.db.log_query = lambda *a, **kw: _logged.append(a)
_feedback, _fb_status = [], [201]       # 24.9: feedback rows captured too, never saved
m.db.save_feedback = lambda row: (_feedback.append(row), _fb_status[0])[1]
fails = 0
def check(name, cond, extra=""):
    global fails
    fails += not cond
    print(f"{'PASS' if cond else 'FAIL'}  {name} {extra}")

BAD = ["../../etc", "7656119894619624", "76561198946196245x", "abc"]
for ep in ["/library", "/popular", "/session/status", "/memory"]:
    for bad in BAD:
        r = c.get(ep, params={"steam_id": bad}, headers={"X-Forwarded-For": ip()})
        check(f"{ep} rejects {bad!r}", r.status_code == 400, r.status_code)
r = c.delete("/memory", params={"steam_id": "../x"}, headers={"X-Forwarded-For": ip()})
check("DELETE /memory rejects bad id", r.status_code == 400, r.status_code)

r = c.post("/ask", json={"question": "hi", "steam_id": "../../x"})
check("/ask bad steam_id → 400 string detail", r.status_code == 400 and isinstance(r.json()["detail"], str), r.status_code)
r = c.post("/ask", json={"question": "x" * 1001, "steam_id": "76561198946196245"})
check("/ask over-long question → 400", r.status_code == 400, r.status_code)
r = c.post("/ask/stream", json={"question": "   ", "steam_id": "76561198946196245"})
check("/ask/stream empty question → 400", r.status_code == 400, r.status_code)

h = [{"question": f"q{i}", "answer": "a" * 5000} for i in range(20)]
req = m.AskReq(question="q", history=h)
check("history trimmed to 6 turns", len(req.history) == 6, len(req.history))
check("history answers clipped", all(len(t["answer"]) <= 602 for t in req.history))
check("history keeps the LAST turns", req.history[-1]["question"] == "q19")

r = c.post("/chart", json={"result": {"steam_id": "../../etc", "last_result": "x"}},
           headers={"X-Forwarded-For": ip()})
check("/chart bad steam_id → 400", r.status_code == 400, r.status_code)
r = c.post("/chart", json={"result": {"last_result": "x" * 70_000}}, headers={"X-Forwarded-For": ip()})
check("/chart oversized → 413", r.status_code == 413, r.status_code)

# rate limits now cover the previously-unmetered endpoints
pop_ip = ip()
codes = [c.get("/popular", params={"steam_id": "bad"}, headers={"X-Forwarded-For": pop_ip}).status_code
         for _ in range(4)]
check("/popular limited after 3/min", codes[-1] == 429, codes)
chart_ip = ip()
codes = [c.post("/chart", json={"result": {}}, headers={"X-Forwarded-For": chart_ip}).status_code
         for _ in range(3)]
check("/chart limited after 2/min", codes[-1] == 429, codes)
status_ip = ip()
codes = [c.get("/session/status", params={"steam_id": "bad"}, headers={"X-Forwarded-For": status_ip}).status_code
         for _ in range(4)]
check("/session/status limited after 3/min", codes[-1] == 429, codes)
r = c.get("/popular", params={"steam_id": "bad"}, headers={"X-Forwarded-For": pop_ip,
                                                              "Origin": m.CORS_ORIGINS[0]})
check("429 carries CORS + Retry-After", r.status_code == 429 and "retry-after" in r.headers
      and "access-control-allow-origin" in r.headers, r.status_code)

# happy paths still work (valid id; fast-path question → no LLM spend)
SID = "76561198946196245"
import shutil, tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
from data_layer import snapshot as _S  # noqa: E402
_src = Path("data/snapshot") / SID
_real_sd, _tmp_sd = _S.SNAPSHOT_DIR, tempfile.mkdtemp()
if (_src / "owned_games.json").exists():
    # A COPY: /library writes library.json + cards.arrow beside the snapshot.
    shutil.copytree(_src, Path(_tmp_sd) / SID)
    _S.SNAPSHOT_DIR = _tmp_sd
if m.has_snapshot(SID):
    r = c.get("/library", params={"steam_id": SID}, headers={"X-Forwarded-For": ip()})
    check("/library valid id → 200", r.status_code == 200, r.status_code)
    lib = r.json()
    check("/library is the summary: no cards, games without achievement lists",
          "cards" not in lib and lib["games"] and "achievements" not in lib["games"][0]
          and lib["tiers"]["all"] == lib["profile"]["total"], list(lib))
    r = c.get("/library", params={"steam_id": SID}, headers={"X-Forwarded-For": ip(), "Accept-Encoding": "gzip"})
    check("/library is gzipped", r.headers.get("content-encoding") == "gzip", r.headers.get("content-encoding"))
    r = c.get("/library/cards", params={"steam_id": SID, "show": "locked", "sort": "common", "limit": 5},
              headers={"X-Forwarded-For": ip()})
    j = r.json()
    check("/library/cards → one page + total", r.status_code == 200 and len(j["cards"]) == 5
          and j["total"] > 5 and not any(x["achieved"] for x in j["cards"]), r.status_code)
    g = lib["games"][0]
    r = c.get("/library/game", params={"steam_id": SID, "appid": g["app"]}, headers={"X-Forwarded-For": ip()})
    check("/library/game → that game's achievements", r.status_code == 200
          and len(r.json()["achievements"]) == g["total"], r.status_code)
    r = c.get("/library/game", params={"steam_id": SID, "appid": 1}, headers={"X-Forwarded-For": ip()})
    check("/library/game unknown appid → 404", r.status_code == 404, r.status_code)
    for bad in [{"tier": "legendary"}, {"sort": "x"}, {"limit": 1000}, {"offset": -1}, {"q": "x" * 101}]:
        r = c.get("/library/cards", params={"steam_id": SID, **bad}, headers={"X-Forwarded-For": ip()})
        check(f"/library/cards rejects {list(bad.items())[0][0]}={str(list(bad.values())[0])[:10]!r}",
              r.status_code == 422, r.status_code)
    for ep in ["/library/cards", "/library/game"]:
        r = c.get(ep, params={"steam_id": "../x", "appid": 1}, headers={"X-Forwarded-For": ip()})
        check(f"{ep} rejects a bad steam_id", r.status_code == 400, r.status_code)
    page_ip = ip()
    codes = [c.get("/library/cards", params={"steam_id": "bad"}, headers={"X-Forwarded-For": page_ip}).status_code
             for _ in range(13)]
    check("/library/cards limited after 4×read/min (12)", codes[-2] == 400 and codes[-1] == 429, codes)
    r = c.post("/ask", json={"question": "what is my rarest achievement?", "steam_id": SID,
                             "history": h}, headers={"X-Forwarded-For": ip()})
    check("/ask valid (fast-path) → 200 + answer", r.status_code == 200 and r.json().get("answer"),
          (r.status_code, r.json().get("route")))
else:
    print("SKIP  happy paths (no local snapshot for", SID, ")")
_S.SNAPSHOT_DIR = _real_sd
shutil.rmtree(_tmp_sd, ignore_errors=True)

# ── 23.6g: the answer-cache key must survive a cosmetic memory rewrite ───────
fp = m._memory_fingerprint
MEM = "- Only plays single-player games\n- Goal: 100% Hollow Knight"
check("memory fingerprint ignores bullet ORDER",
      fp(MEM) == fp("- Goal: 100% Hollow Knight\n- Only plays single-player games"))
check("memory fingerprint ignores case/whitespace",
      fp(MEM) == fp("-   only plays SINGLE-PLAYER games\n- goal: 100% hollow knight"))
check("memory fingerprint changes on a real new fact",
      fp(MEM) != fp(MEM + "\n- Prefers short games"))
check("empty memory is stable", fp("") == fp(None))
k1 = m._answer_cache_key(m.AskReq(question="rarest?", steam_id=SID), MEM)
k2 = m._answer_cache_key(m.AskReq(question="  Rarest? ", steam_id=SID), MEM + "  ")
check("same question + same memory shape → same cache key", k1 is not None and k1 == k2, f"{k1} vs {k2}")

# ── 23.6g: the answer-cache key must survive a cosmetic memory rewrite ───────
fp = m._memory_fingerprint
MEM = "- Only plays single-player games\n- Goal: 100% Hollow Knight"
check("memory fingerprint ignores bullet ORDER",
      fp(MEM) == fp("- Goal: 100% Hollow Knight\n- Only plays single-player games"))
check("memory fingerprint ignores case/whitespace",
      fp(MEM) == fp("-   only plays SINGLE-PLAYER games\n- goal: 100% hollow knight"))
check("memory fingerprint changes on a real new fact",
      fp(MEM) != fp(MEM + "\n- Prefers short games"))
check("empty memory is stable", fp("") == fp(None))
k1 = m._answer_cache_key(m.AskReq(question="rarest?", steam_id=SID), MEM)
k2 = m._answer_cache_key(m.AskReq(question="  Rarest? ", steam_id=SID), MEM + "  ")
check("same question + same memory shape → same cache key", k1 is not None and k1 == k2, f"{k1} vs {k2}")

# ── 23.4b: memory is gated on a VERIFIED (Steam OpenID) identity ─────────────
OTHER = "76561197960265728"
tok = m.issue_auth_token(SID)
check("a token is issued (AUTH_SECRET configured)", bool(tok))
H = {"X-Hundo-Auth": tok, "X-Forwarded-For": ip()}

r = c.get("/memory", params={"steam_id": SID}, headers={"X-Forwarded-For": ip()})
check("GET /memory without a token → empty + verified:false",
      r.status_code == 200 and r.json() == {"memory": "", "verified": False}, r.json())
r = c.get("/memory", params={"steam_id": SID}, headers=H)
check("GET /memory WITH the token → verified:true",
      r.status_code == 200 and r.json().get("verified") is True, r.status_code)
r = c.get("/memory", params={"steam_id": OTHER}, headers={**H, "X-Forwarded-For": ip()})
check("a token for one id can't read ANOTHER id's memory", r.json().get("verified") is False, r.json())
r = c.request("DELETE", "/memory", params={"steam_id": SID}, headers={"X-Forwarded-For": ip()})
check("DELETE /memory without a token → 403", r.status_code == 403, r.status_code)

def _req(token: str):
    return m.Request({"type": "http", "headers": [(b"x-hundo-auth", token.encode())]})

for bad, label in [
    (f"{SID}.99999999999.deadbeefdeadbeefdeadbeefdeadbeef", "forged signature"),
    (f"{OTHER}." + tok.split(".", 1)[1], "swapped steam_id, kept signature"),
    (tok.replace(".", "-"), "malformed token"),
    ("", "empty token"),
]:
    check(f"rejected: {label}", m.verified_steam_id(_req(bad)) is None)

import hmac as _h, hashlib as _hl
from config import AUTH_SECRET as _S
_body = f"{SID}.{int(time.time()) - 10}"
_expired = f"{_body}.{_h.new(_S.encode(), _body.encode(), _hl.sha256).hexdigest()[:32]}"
check("rejected: expired but correctly signed token", m.verified_steam_id(_req(_expired)) is None)
check("accepted: a valid token round-trips", m.verified_steam_id(_req(tok)) == SID)

# ── 17.12: /demo/plan — rate-limited, 404 without a demo, and the plan itself
check("/demo/plan is rate-limited (read bucket)", "/demo/plan" in m._RATE_RULES)
_saved = m.DEMO_STEAM_ID
m.DEMO_STEAM_ID = ""
r = c.get("/demo/plan", headers={"X-Forwarded-For": ip()})
check("/demo/plan → 404 when no demo is configured", r.status_code == 404, r.status_code)
# The demo alias must never reach vanity resolution ("demo" is a real Steam
# custom URL → a stranger's profile under the demo button).
_resolved, _real_resolve = [], m.resolve_steam_id
m.resolve_steam_id = lambda p: _resolved.append(p) or "76561190000000003"
r = c.post("/session", json={"profile": "demo"}, headers={"X-Forwarded-For": ip()})
check("/session 'demo' → 404 when no demo is configured", r.status_code == 404, r.status_code)
check("/session 'demo' → readable demo message", "demo isn't available" in str(r.json().get("detail")))
check("/session 'demo' never calls the Steam resolver", _resolved == [], _resolved)
m.resolve_steam_id = _real_resolve
m.DEMO_STEAM_ID = _saved

# ── code review 2026-09-24, fix 7: a build waiting for a pool worker is QUEUED,
# not stuck — the poller gets queued:true (and pauses its stall timer); a queue
# older than SNAPSHOT_WAIT_MAX died with its process → retry hint; the worker
# flips it to "building" when it starts. Everything external is stubbed here.
QID, QID2 = "76561190000000001", "76561190000000002"  # below the lowest real SteamID64 — nobody's account
_saved_fns = dict(has_snapshot=m.has_snapshot, ensure_snapshot=m.ensure_snapshot,
                  resolve_steam_id=m.resolve_steam_id, is_private=m.is_private_owned_payload,
                  record=m._record_snapshot_meta, sweep_c=m._sweep_charts, sweep_s=m._sweep_snapshots,
                  pool=m._BUILD_POOL, get_snap=m.db.get_snapshot, up_snap=m.db.upsert_snapshot,
                  up_user=m.db.upsert_user, owned=m.steam_client.get_owned_games,
                  ens_lib=m.ensure_library)
_db_writes = []
m.has_snapshot = lambda s: False
m.db.get_snapshot = lambda s: None
m.db.upsert_snapshot = lambda s, **kw: _db_writes.append(kw.get("status"))
m.db.upsert_user = lambda *a, **kw: None
status = lambda sid: c.get("/session/status", params={"steam_id": sid},
                           headers={"X-Forwarded-For": ip()}).json()

m.cache.set(m._status_key(QID), m._queued_status(), 60)
r = status(QID)
check("status: fresh queue → building + queued:true", r.get("status") == "building" and r.get("queued") is True, r)
m.cache.set(m._status_key(QID), f"queued:{int(time.time()) - m.SNAPSHOT_WAIT_MAX - 5}", 60)
r = status(QID)
check("status: queue older than SNAPSHOT_WAIT_MAX → failed + retry hint",
      r.get("status") == "failed" and "load the profile again" in r.get("error", ""), r)
m.cache.set(m._status_key(QID), "building", 60)
m.cache.set(m._progress_key(QID), "3/10", 60)
r = status(QID)
check("status: running build → progress, no queued flag",
      r.get("status") == "building" and "queued" not in r and r["progress"]["done"] == 3, r)
# Redis down / key gone → the DB row is the fallback, and it knows "queued" too
m.db.get_snapshot = lambda s: {"status": "queued", "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
r = status(QID2)
check("status: no cache entry + DB row 'queued' → queued:true", r.get("status") == "building" and r.get("queued") is True, r)
m.db.get_snapshot = lambda s: None

# /session marks the build queued BEFORE it reaches the pool (DB mirror too)
_submitted = []
class _Pool:
    def submit(self, fn, sid, *a):
        _submitted.append(m.cache.get(m._status_key(sid)))
m._BUILD_POOL = _Pool()
m.resolve_steam_id = lambda p: QID2
m.is_private_owned_payload = lambda o: False
m.steam_client.get_owned_games = lambda s: {"response": {"game_count": 1}}
m._sweep_charts = m._sweep_snapshots = lambda: 0
_db_writes.clear()
r = c.post("/session", json={"profile": "somebody"}, headers={"X-Forwarded-For": ip()}).json()
check("/session: new build is queued when submitted",
      r.get("status") == "building" and len(_submitted) == 1 and str(_submitted[0]).startswith("queued:"), (r, _submitted))
check("/session: DB row mirrors 'queued'", _db_writes == ["queued"], _db_writes)
# a refresh while one is queued doesn't stack a second build
_submitted.clear()
m.cache.set(m._status_key(QID), m._queued_status(), 60)
check("refresh while queued → not started again", m._refresh_in_background(QID) is False and _submitted == [], _submitted)

# the worker flips queued → building as it starts; only a FIRST build writes the DB row
_seen = {}
m.ensure_snapshot = lambda sid, **kw: _seen.setdefault(sid, m.cache.get(m._status_key(sid)))
m._record_snapshot_meta = lambda sid: None
_lib_built = {}     # sid → build status at the moment the library was precomputed
m.ensure_library = lambda sid: _lib_built.setdefault(sid, m.cache.get(m._status_key(sid)))
_db_writes.clear()
m.cache.set(m._status_key(QID), m._queued_status(), 60)
m._run_build(QID, {})
check("worker: queued → building when it starts", _seen.get(QID) == "building", _seen)
check("worker: first build mirrors 'building' to the DB", _db_writes == ["building"], _db_writes)
_db_writes.clear()
m._run_build(QID2, None, True)
check("worker: a refresh leaves the DB row alone at start", "building" not in _db_writes, _db_writes)
check("worker: library precomputed BEFORE the status says ready",
      _lib_built == {QID: "building", QID2: "building"} and m.cache.get(m._status_key(QID)) == "ready", _lib_built)

# 24.4: a private profile → 403 with the message the frontend's panel keys on;
# "I've changed it — try again" must re-check Steam, not replay the failure.
m.is_private_owned_payload = _saved_fns["is_private"]
m.steam_client.get_owned_games = lambda s: {"response": {}}          # Steam's private shape
_db_writes.clear(); _submitted.clear()
r = c.post("/session", json={"profile": "somebody"}, headers={"X-Forwarded-For": ip()})
check("private: /session → 403 with the message the panel recognises",
      r.status_code == 403 and r.json()["detail"].startswith("This Steam profile is private")
      and m.PRIVATE_PROFILE_MSG.startswith("This Steam profile is private"), (r.status_code, r.text[:80]))
check("private: recorded as failed, no build started", _db_writes == ["failed"] and _submitted == [], (_db_writes, _submitted))
m.steam_client.get_owned_games = lambda s: {"response": {"game_count": 1, "games": [{"appid": 1}]}}   # now public
r = c.post("/session", json={"profile": "somebody"}, headers={"X-Forwarded-For": ip()})
check("private: retry after going public starts the build (old failure not replayed)",
      r.status_code == 200 and r.json().get("status") == "building" and len(_submitted) == 1, (r.status_code, r.text[:80]))

# 24.5 funnel: every profile load logs its outcome (background thread → wait a moment)
time.sleep(0.3)
_routes = [(a[0], a[2]) for a in _logged if str(a[2]).startswith("session:")]
check("funnel: private + new build both logged as session rows",
      (QID2, "session:private") in _routes and (QID2, "session:building") in _routes, _routes)
def _nf(p): raise m.SteamResolveError("No Steam account found for that profile")
m.resolve_steam_id = _nf
_logged.clear()
r = c.post("/session", json={"profile": "nobody-here"}, headers={"X-Forwarded-For": ip()})
time.sleep(0.3)
check("funnel: unknown profile → 404 + session:not_found (what was typed is NOT stored)",
      r.status_code == 404 and [(a[0], a[1], a[2]) for a in _logged] == [(None, "", "session:not_found")], _logged)
_logged.clear()
m._log_ask("76561190000000031", True, "q?", "fastpath:x", 5)
m._log_ask("76561190000000031", False, "q?", "fastpath:x", 5)
check("funnel: demo questions log as 'demo', own questions as the real id",
      [a[0] for a in _logged] == ["demo", "76561190000000031"], _logged)

# 24.15: /session/refresh on the demo echoed the demo's REAL steam_id (live leak)
_saved_demo, _saved_rib = m.DEMO_STEAM_ID, m._refresh_in_background
m.DEMO_STEAM_ID, m.has_snapshot, m._refresh_in_background = "76561190000000099", (lambda s: True), (lambda s: True)
r = c.post("/session/refresh", json={"steam_id": "demo"}, headers={"X-Forwarded-For": ip()})
check("refresh: demo answers with the alias, never the real id",
      r.status_code == 200 and r.json().get("steam_id") == "demo" and "76561190000000099" not in r.text, r.text[:120])
m.DEMO_STEAM_ID, m._refresh_in_background = _saved_demo, _saved_rib

(m.has_snapshot, m.ensure_snapshot, m.resolve_steam_id, m.is_private_owned_payload, m._record_snapshot_meta,
 m._sweep_charts, m._sweep_snapshots, m._BUILD_POOL, m.db.get_snapshot, m.db.upsert_snapshot,
 m.db.upsert_user, m.steam_client.get_owned_games, m.ensure_library) = _saved_fns.values()

# GC never sweeps the demo library (2026-11-18: a quiet month swept it → /demo/plan 404)
_sv = dict(using=m.db.using_db, stale=m.db.stale_snapshots, clear=m.clear_snapshot,
           delete=m.db.delete_snapshot, demo=m.DEMO_STEAM_ID)
_cleared = []
m.DEMO_STEAM_ID = QID
m.db.using_db = lambda: True
m.db.stale_snapshots = lambda cutoff: [QID, QID2]
m.clear_snapshot = _cleared.append
m.db.delete_snapshot = lambda s: None
try:
    n = m._sweep_snapshots()
    check("sweep: skips the demo, sweeps the rest", _cleared == [QID2] and n == 1, (_cleared, n))
finally:
    (m.db.using_db, m.db.stale_snapshots, m.clear_snapshot, m.db.delete_snapshot,
     m.DEMO_STEAM_ID) = _sv.values()

from data_layer.library import next_plan
_lib = {
    "curator": {"closest": {"game": "B", "pct": 75.0, "remaining": 1}},
    "games": [
        {"game": "A", "total": 4, "unlocked": 4, "pct": 100.0, "achievements": []},
        {"game": "B", "total": 4, "unlocked": 3, "pct": 75.0, "achievements": [
            {"name": "done", "desc": "x", "pct": 50.0, "hidden": False, "achieved": True},
            {"name": "hard", "desc": "y", "pct": 2.0, "hidden": False, "achieved": False},
            {"name": "easy", "desc": "z", "pct": 40.0, "hidden": False, "achieved": False},
            {"name": "mystery", "desc": "", "pct": None, "hidden": True, "achieved": False},
            {"name": "All done", "desc": "Obtain all achievements.", "pct": 1.0, "hidden": False, "achieved": False},
        ]},
    ],
}
_plan = next_plan(_lib)
check("next_plan picks the curator's closest game", _plan and _plan["game"] == "B" and _plan["left"] == 1)
check("next_plan orders locked easiest-first, unknown rarity last", [a["name"] for a in _plan["locked"]] == ["easy", "hard", "mystery"])
check("next_plan splits the meta-achievement out", _plan["meta"] and _plan["meta"]["name"] == "All done")
check("next_plan keeps the hidden flag", _plan["locked"][2]["hidden"] is True)
check("next_plan → None when every game is complete", next_plan({"curator": {}, "games": [_lib["games"][0]]}) is None)

# ── 17.14: the app's how-to template shares ONE cached guide across users ─────
# Everything external is stubbed; the cache is the in-memory one (see top).
GQ = 'How do I unlock "Getting Greedy" in Dragon Ball Z: Kakarot?'
GQ_CAPS = 'How do I unlock "Getting Greedy" in DRAGON BALL Z: KAKAROT?'
A, B = "76561190000000011", "76561190000000012"   # below the lowest real SteamID64
key = lambda q, sid, mem="", hist=None: m._answer_cache_key(
    m.AskReq(question=q, steam_id=sid, history=hist), mem, sid)
kA = key(GQ, A)
check("template → shared guide key", bool(kA) and kA.startswith(m._SHARED_PREFIX), kA)
# pinned: guides already cached in production (since 9e0f07e) must keep hitting
check("shared key format unchanged: prefix + sha1('game|achievement')",
      kA == m._SHARED_PREFIX + hashlib.sha1(b"dragon ball z: kakarot|getting greedy").hexdigest(), kA)
check("shared key: same for another user, other memory, a follow-up, other casing",
      kA == key(GQ, B, "- Goal: 100% Hollow Knight") == key(GQ, B, hist=[{"question": "q", "answer": "a"}])
      == key(GQ_CAPS, B))
check("shared key: another achievement → another key",
      kA != key('How do I unlock "Only the Finest" in Dragon Ball Z: Kakarot?', A))
check("typed how-to (no quotes) keeps the per-user path",
      not (key("How do I unlock Getting Greedy in Dragon Ball Z: Kakarot?", A) or "").startswith(m._SHARED_PREFIX))

SRC = [{"title": "Guide", "url": "https://example.com/g", "content": "summon Shenron"}]
m._answer_cache_put(kA, {"route": "howto", "answer": "Summon Shenron 5 times.", "sources": SRC,
                         "plan": "p", "done": True, "question": GQ, "steam_id": A,
                         "memory": "- A's private goal", "llm_usage": {"llm_calls": 1}})
hit = m._answer_cache_get(kA, GQ_CAPS, B)
check("shared hit serves the guide", hit and hit["answer"] == "Summon Shenron 5 times." and hit["sources"] == SRC, hit)
check("shared hit carries the REQUESTER's echo, not the first asker's",
      hit and hit["steam_id"] == B and hit["question"] == GQ_CAPS and hit.get("cached") is True, hit)
check("shared entry never stores memory / usage", hit and "memory" not in hit and "llm_usage" not in hit, hit)
hit = m._answer_cache_get(kA, GQ, m.DEMO_STEAM_ID or A, demo=True)
check("shared hit for the demo → alias, never a real id", hit and hit["steam_id"] == m.DEMO_ALIAS, hit)

kN = key('How do I unlock "Nope" in Nowhere?', A)
m._answer_cache_put(kN, {"route": "howto", "answer": "I couldn't find a guide", "sources": [], "done": True})
check("a sourceless 'couldn't find a guide' is NOT cached (shared)", m._answer_cache_get(kN) is None)
kP = key("How do I get the nope achievement in Nowhere?", A)
if kP:
    m._answer_cache_put(kP, {"route": "howto", "answer": "I couldn't find a guide", "sources": [], "done": True})
check("…nor on the per-user path", not kP or m._answer_cache_get(kP) is None)
kX = key('How do I unlock "Odd" in Route?', A)
m._answer_cache_put(kX, {"route": "analysis", "answer": "42", "done": True})
check("a shared key only ever stores a how-to", m._answer_cache_get(kX) is None)

# end to end: the second user's click never reaches the agent
_saved_ask = dict(run=m.run, fast=m.fast_answer, log=m.db.log_query)
_runs = []
def _fake_run(q, steam_id=None, history=None, with_insight=False, memory=None, hidden=None):
    _runs.append(steam_id)
    return {"route": "howto", "answer": "Collect the balls.", "sources": SRC, "plan": "p",
            "done": True, "question": q, "steam_id": steam_id, "memory": memory}
m.run, m.fast_answer, m.db.log_query = _fake_run, (lambda q, s, h=None: None), (lambda *a, **kw: None)
Q2 = 'How do I unlock "Wish Granted" in Dragon Ball Z: Kakarot?'
r1 = c.post("/ask", json={"question": Q2, "steam_id": A}, headers={"X-Forwarded-For": ip()}).json()
r2 = c.post("/ask", json={"question": Q2, "steam_id": B}, headers={"X-Forwarded-For": ip()}).json()
check("/ask: first asker runs the agent, second is served from the shared guide",
      _runs == [A] and not r1.get("cached") and r2.get("cached") is True and r2.get("steam_id") == B,
      (_runs, r2.get("steam_id")))
body = c.post("/ask/stream", json={"question": Q2, "steam_id": B},
              headers={"X-Forwarded-For": ip()}).text
check("/ask/stream: shared guide is one instant result event, no agent run",
      _runs == [A] and body.count("event: result") == 1 and '"cached": true' in body, (_runs, body[:120]))
m.run, m.fast_answer, m.db.log_query = _saved_ask["run"], _saved_ask["fast"], _saved_ask["log"]

# 24.3: global daily AI spend cap. Every agent run's token usage is priced and summed
# per UTC day; at the cap new agent runs stop, fast-path answers keep working.
_sv3 = dict(run=m.run, fast=m.fast_answer, log=m.db.log_query, key=m._spend_key, cap=m.LLM_DAILY_BUDGET_USD)
_ran = []
def _paid_run(q, steam_id=None, history=None, with_insight=False, memory=None, hidden=None):
    _ran.append(q)
    return {"answer": "ok", "route": "analysis", "done": True,
            "llm_usage": {"llm_calls": 1, "prompt_tokens": 1_000_000, "cache_hit_tokens": 250_000,
                          "completion_tokens": 100_000}}
def _paid_stream(q, steam_id=None, history=None, with_insight=False, memory=None, hidden=None):
    yield "result", _paid_run(q)
_sv3["stream"] = m.run_stream
m.run, m.run_stream, m.db.log_query = _paid_run, _paid_stream, (lambda *a, **kw: None)
m.fast_answer = lambda q, s, h=None: ({"answer": "fast", "route": "fastpath:x", "done": True} if q == "FAST" else None)
m._spend_key = lambda: "llm:spend:test-" + _RUN
m.LLM_DAILY_BUDGET_USD = 1.5
SA = "76561190000000021"
def _ask(q):
    return c.post("/ask", json={"question": q, "steam_id": SA}, headers={"X-Forwarded-For": ip()})
# 750k miss × 1.32 + 250k hit × 0.044 + 100k out × 3.96 = 0.99 + 0.011 + 0.396 = $1.397
r = _ask("spend one")
check("spend cap: a run's tokens are priced into the day's total (micro-USD)",
      r.status_code == 200 and m.cache.incr(m._spend_key(), 60, 0) == 1_397_000, m.cache.incr(m._spend_key(), 60, 0))
r = _ask("spend two")
check("spend cap: under the cap ($1.397 < $1.50) the next question still runs",
      r.status_code == 200 and _ran == ["spend one", "spend two"])
r = _ask("spend three")
check("spend cap: at/over the cap → 429 with the friendly message, agent NOT run",
      r.status_code == 429 and "today's limit" in r.json().get("detail", "") and len(_ran) == 2, (r.status_code, r.text[:90]))
body = c.post("/ask/stream", json={"question": "spend four", "steam_id": SA}, headers={"X-Forwarded-For": ip()}).text
check("spend cap: /ask/stream answers with the message as one result event, agent NOT run",
      "today's limit" in body and body.count("event: result") == 1 and len(_ran) == 2, body[:120])
r = _ask("FAST")
check("spend cap: fast-path answers still work at the cap", r.status_code == 200 and r.json().get("answer") == "fast")
m._spend_key = lambda: "llm:spend:test-nextday-" + _RUN
check("spend cap: a new UTC day starts from zero", _ask("next day").status_code == 200 and _ran[-1] == "next day")
m.LLM_DAILY_BUDGET_USD = 0
m._spend_key = lambda: "llm:spend:test-" + _RUN
check("spend cap: 0 disables it", _ask("disabled").status_code == 200)
m.run, m.run_stream, m.fast_answer, m.db.log_query, m._spend_key, m.LLM_DAILY_BUDGET_USD = (
    _sv3["run"], _sv3["stream"], _sv3["fast"], _sv3["log"], _sv3["key"], _sv3["cap"])

# 24.2 (VPS behind a Cloudflare Tunnel): the client IP comes from CF-Connecting-IP;
# a client-sent X-Forwarded-For must NOT choose the rate-limit bucket there.
from starlette.requests import Request as _Req
def _req(h): return _Req({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in h.items()],
                          "client": ("172.18.0.3", 1)})
_saved_hdr = m.CLIENT_IP_HEADER
check("client ip (Render default): first X-Forwarded-For hop",
      m._client_ip(_req({"X-Forwarded-For": "1.2.3.4, 10.0.0.1"})) == "1.2.3.4")
m.CLIENT_IP_HEADER = "cf-connecting-ip"
check("client ip (tunnel): CF-Connecting-IP wins over a forged X-Forwarded-For",
      m._client_ip(_req({"X-Forwarded-For": "6.6.6.6", "CF-Connecting-IP": "1.2.3.4"})) == "1.2.3.4")
check("client ip (tunnel): no CF header → the socket peer, never X-Forwarded-For",
      m._client_ip(_req({"X-Forwarded-For": "6.6.6.6"})) == "172.18.0.3")
m.CLIENT_IP_HEADER = _saved_hdr

# 24.10: the daily job deletes query_log rows older than 12 months (privacy page promise).
from datetime import datetime as _dt, timezone as _tz, timedelta as _td
_age = _dt.now(_tz.utc) - _dt.fromisoformat(m._query_log_cutoff())
check("privacy: query_log prune cutoff is 365 days back", abs(_age - _td(days=365)) < _td(minutes=1), _age)

# 24.9 feedback form: validation, what's stored, what reaches Discord, the limit.
_posts = []
class _Ok: ok = True
_sv_post, _sv_hook = m.requests.post, m.FUNNEL_WEBHOOK_URL
m.requests.post = lambda url, **kw: (_posts.append(kw["json"]), _Ok())[1]
m.FUNNEL_WEBHOOK_URL = "https://discord.invalid/hook"
def _fb(body, addr=None): return c.post("/feedback", json=body, headers={"X-Forwarded-For": addr or ip()})
r = _fb({"message": "   "})
check("feedback: empty message → 400 string detail", r.status_code == 400 and isinstance(r.json()["detail"], str), r.status_code)
check("feedback: over 1000 chars → 400", _fb({"message": "x" * 1001}).status_code == 400)
check("feedback: bad email → 400", _fb({"message": "hi", "email": "not-an-email"}).status_code == 400)
check("feedback: nothing saved or posted for rejected input", not _feedback and not _posts, (_feedback, _posts))
r = _fb({"message": " Roadmap was great @everyone ", "would_pay": "maybe", "email": "a@b.co",
         "steam_id": "demo", "page": "plan"})
check("feedback: valid → 200 and saved as given",
      r.status_code == 200 and _feedback[-1] == {"message": "Roadmap was great @everyone", "would_pay": "maybe",
                                                 "email": "a@b.co", "steam_id": "demo", "page": "plan"}, _feedback)
check("feedback: Discord gets the text but NEVER the email, and can't @mention",
      "Roadmap was great" in _posts[-1]["content"] and "a@b.co" not in _posts[-1]["content"]
      and "email: yes" in _posts[-1]["content"] and _posts[-1]["allowed_mentions"] == {"parse": []}, _posts)
_fb({"message": "x", "would_pay": "lots", "steam_id": "../etc", "page": "<script>"})
check("feedback: unknown would_pay / steam_id / page are dropped, not stored",
      (_feedback[-1]["would_pay"], _feedback[-1]["steam_id"], _feedback[-1]["page"]) == (None, None, None), _feedback[-1])
_fb_status[0] = 500
check("feedback: DB down but Discord OK → still 200", _fb({"message": "x"}).status_code == 200)
m.FUNNEL_WEBHOOK_URL = ""
check("feedback: DB down AND no Discord → 503 (never a silent loss)", _fb({"message": "x"}).status_code == 503)
_fb_status[0] = 201
a = ip()
codes = [_fb({"message": f"spam {i}"}, a).status_code for i in range(4)]
check("feedback: 4th in a minute from one IP → 429", codes == [200, 200, 200, 429], codes)
m.requests.post, m.FUNNEL_WEBHOOK_URL = _sv_post, _sv_hook

# 24.18 hide-a-game: the hidden list reaches the fast path + agent, is trimmed (never
# rejected), splits the answer cache, and /report/dead counts people without their id.
_sv18 = dict(run=m.run, fast=m.fast_answer, log=m.db.log_query)
_seen = []
m.fast_answer = lambda q, s, h=None: (_seen.append(("fast", h)), None)[1]
m.run = lambda q, steam_id=None, history=None, with_insight=False, memory=None, hidden=None: (
    _seen.append(("run", hidden)), {"answer": "ok", "route": "analysis", "done": True})[1]
m.db.log_query = lambda *a, **kw: None
SH = "76561190000000031"
r = c.post("/ask", json={"question": "hidden one", "steam_id": SH, "hidden": [570, 0, -3, 570, 2**40, 10]},
           headers={"X-Forwarded-For": ip()})
check("hidden: trimmed (positive, deduped, sorted) and passed to fast path AND agent",
      r.status_code == 200 and _seen == [("fast", [10, 570]), ("run", [10, 570])], _seen)
r = c.post("/ask", json={"question": "hidden two", "steam_id": SH, "hidden": list(range(1, 900))},
           headers={"X-Forwarded-For": ip()})
check("hidden: capped at 500", r.status_code == 200 and len(_seen[-1][1]) == 500, len(_seen[-1][1] or []))
r = c.post("/ask", json={"question": "hidden three", "steam_id": SH, "hidden": []}, headers={"X-Forwarded-For": ip()})
check("hidden: empty list → None", _seen[-1] == ("run", None), _seen[-1])
r = c.post("/ask", json={"question": "x", "steam_id": SH, "hidden": "570"}, headers={"X-Forwarded-For": ip()})
check("hidden: not a list → rejected", r.status_code == 422, r.status_code)
m.run, m.fast_answer, m.db.log_query = _sv18["run"], _sv18["fast"], _sv18["log"]
_k = lambda h: m._answer_cache_key(m.AskReq(question="easy wins?", steam_id=SID, hidden=h), "")
check("hidden: list changes the answer-cache key, order doesn't", _k([1, 2]) != _k(None) and _k([2, 1]) == _k([1, 2])
      and _k(None) == _k([]), (_k(None), _k([1, 2])))
check("hidden: never echoed back to the browser", "hidden" not in m._serialize({"answer": "a", "hidden": {1: "x"}}))

_reports = []
_sv_rep = dict(save=m.db.save_dead_report, has=m.has_snapshot, load=m.load_frames)
m.db.save_dead_report = lambda appid, reporter: _reports.append((appid, reporter)) or 201
m.has_snapshot = lambda sid: True
import pandas as _pd
m.load_frames = lambda sid: {"games": _pd.DataFrame({"appid": [570, 730], "name": ["A", "B"]})}
def _rep(appid, sid=SH, addr=None):
    return c.post("/report/dead", json={"appid": appid, "steam_id": sid}, headers={"X-Forwarded-For": addr or ip()})
check("report: game outside the library → 400, nothing saved", _rep(999).status_code == 400 and not _reports, _reports)
check("report: bad steam_id → 400", _rep(570, "123").status_code == 400)
r1, r2 = _rep(570), _rep(570)
check("report: owned game → 200; same person twice = same reporter", r1.status_code == r2.status_code == 200
      and len(_reports) == 2 and _reports[0] == _reports[1], _reports)
_rep(570, "76561190000000032")
check("report: a different person gets a different reporter", _reports[2][1] != _reports[0][1])
check("report: no raw Steam ID stored", all(SH not in rep and "76561190000000032" not in rep for _, rep in _reports), _reports)
a = ip()
codes = [_rep(570, addr=a).status_code for _ in range(11)]
check("report: 11th in a minute from one IP → 429", codes[:10] == [200] * 10 and codes[10] == 429, codes)
m.db.save_dead_report, m.has_snapshot, m.load_frames = _sv_rep["save"], _sv_rep["has"], _sv_rep["load"]

print(f"\n{'ALL PASSED' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
