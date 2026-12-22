"""Build-integrity checks for 23.3a: a snapshot whose Steam calls partly failed
must NOT be stored as ready. Fully offline — Steam + object storage are stubbed.
Run: PYTHONPATH=. python eval/snapshot_build_check.py"""
import collections, json, os, sys, tempfile
import pandas as pd
from pathlib import Path

# "" (not pop): load_dotenv() never overrides an existing var, so the shared game
# cache stays in-memory and this suite can't touch production Upstash.
os.environ["UPSTASH_REDIS_REST_URL"] = ""

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from data_layer import snapshot as S, cache

_results = []
def check(label, ok, detail=""):
    _results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"\n      {detail}" if detail and not ok else ""))

SID = "76561197960287930"
OWNED = {"response": {"games": [{"appid": i, "name": f"Game {i}"} for i in range(10)]}}


class FakeSteam:
    """fail_for = {(kind, appid)} that raise; `heal_on_retry` makes them succeed
    the second time they're called (models a transient 429 the retry pass fixes)."""
    def __init__(self, fail_for=(), heal_on_retry=False, owned=None):
        self.fail_for, self.heal_on_retry = set(fail_for), heal_on_retry
        self.seen = set()
        self.owned = owned or OWNED
        self.calls = collections.Counter()
    def _maybe_fail(self, kind, appid):
        self.calls[kind] += 1
        key = (kind, appid)
        if key in self.fail_for:
            if self.heal_on_retry and key in self.seen:
                return
            self.seen.add(key)
            raise RuntimeError("simulated Steam 429")
    def get_owned_games(self, sid): return self.owned
    def get_schema_for_game(self, appid):
        self._maybe_fail("schema", appid)
        return {"game": {"gameName": f"Game {appid}", "availableGameStats": {
            "achievements": [{"name": "A1", "displayName": "First", "description": "d", "hidden": 0,
                              "icon": f"{S._ICON_PREFIX}{appid}/i.jpg", "icongray": "g.jpg", "defaultvalue": 0}],
            "stats": [{"name": "kills"}]}}}
    def get_player_achievements(self, sid, appid):
        self._maybe_fail("ach", appid)
        return {"playerstats": {"gameName": "x", "achievements": [{"apiname": "A1", "achieved": 1, "unlocktime": 5}]}}
    def get_global_achievement_pct(self, appid):
        self._maybe_fail("pct", appid); return {"achievementpercentages": {"achievements": []}}


class NoStorage:
    def using_supabase(self): return False


def run_build(fake, sid=SID, keep_cache=False):
    """Build into a throwaway SNAPSHOT_DIR. Returns (error_or_None, snapshot_dir).
    The shared game cache is wiped first unless keep_cache (= a later user)."""
    if not keep_cache:
        with cache._mem_lock:
            cache._mem.clear()
    tmp = Path(tempfile.mkdtemp())
    real_sd, real_client, real_storage = S.SNAPSHOT_DIR, S.steam_client, S.storage
    S.SNAPSHOT_DIR, S.steam_client, S.storage = str(tmp), fake, NoStorage()
    try:
        S.build_snapshot(sid)
        return None, tmp / sid
    except Exception as e:
        return e, tmp / SID
    finally:
        S.SNAPSHOT_DIR, S.steam_client, S.storage = real_sd, real_client, real_storage


# 1. clean build
err, d = run_build(FakeSteam())
check("clean build succeeds", err is None, repr(err))
check("clean build writes the readiness marker LAST", (d / "owned_games.json").exists())
meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
check("meta.json records no failures", meta.get("failed") == [] and meta.get("calls") == 30, meta)

# 2. transient failures that heal on the retry pass → complete snapshot
err, d = run_build(FakeSteam(fail_for={("schema", 1), ("pct", 2), ("ach", 3)}, heal_on_retry=True))
meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
check("transient failures are retried and recovered", err is None and meta.get("failed") == [],
      f"{err!r} {meta.get('failed')!r}")

# 3. a few permanent failures (<=10%) → build completes, failures RECORDED
err, d = run_build(FakeSteam(fail_for={("schema", 4), ("pct", 5)}))
meta = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
check("small failure rate still builds", err is None, repr(err))
check("…and records the failed calls in meta.json",
      sorted(map(tuple, meta.get("failed", []))) == [("pct", 5), ("schema", 4)], meta.get("failed"))

# 4. too many permanent failures (>10%) → LOUD failure, no ready snapshot
bad = {(k, a) for a in range(4) for k in ("schema", "ach", "pct")}   # 12/30 = 40%
err, d = run_build(FakeSteam(fail_for=bad))
check("high failure rate raises SnapshotIncompleteError", isinstance(err, S.SnapshotIncompleteError), repr(err))
check("…and NO readiness marker is written (snapshot never looks ready)",
      not (d / "owned_games.json").exists())
check("…and the message tells the user to retry", "try again" in str(err).lower(), str(err))

# ---- 24.1: skip games without achievements + shared per-game cache ----
FLAGGED = {"response": {"games": [
    {"appid": i, "name": f"Game {i}", **({"has_community_visible_stats": True} if i < 4 else {})}
    for i in range(10)]}}

# 5. only games with the stats flag get per-game calls
f = FakeSteam(owned=FLAGGED)
err, d = run_build(f)
fr5 = S.frames_from_dir(d) if err is None else {}
ach_parquet = pd.read_parquet(d / "achievements.parquet") if err is None else pd.DataFrame()
check("flagged library: only the 4 flagged games are fetched (12 calls, not 30)",
      err is None and sum(f.calls.values()) == 12, f"{err!r} {dict(f.calls)}")
check("…achievement rows exist only for the 4 flagged games",
      sorted(set(fr5["achievements"]["appid"])) == [0, 1, 2, 3])
check("…and the frames still list all 10 games", len(fr5["games"]) == 10)

# 6. a LATER user owning the same games reuses the shared schema + global %
g = FakeSteam(owned=FLAGGED)
err, d = run_build(g, sid="76561190000000002", keep_cache=True)
meta = json.loads((d / "meta.json").read_text()) if err is None else {}
check("later user: zero schema/global-% calls, only their own 4 unlock calls",
      err is None and dict(g.calls) == {"ach": 4}, f"{err!r} {dict(g.calls)}")
check("…meta.json counts 8 shared-cache hits", meta.get("cached") == 8, meta)
check("…and the cached data reaches the frames (4 achievement rows)",
      err is None and len(S.frames_from_dir(d)["achievements"]) == 4)

# 7. safety net: Steam sent the flag for NO game → fetch everything (as before)
f = FakeSteam()
err, _ = run_build(f)
check("no stats flags at all → every game is fetched (30 calls)",
      err is None and sum(f.calls.values()) == 30, dict(f.calls))

# 8. a failed fetch is never cached: the next user calls Steam for it again
run_build(FakeSteam(owned=FLAGGED, fail_for={("schema", 1)}))
h = FakeSteam(owned=FLAGGED)
run_build(h, sid="76561190000000003", keep_cache=True)
check("failed schema fetch is not cached (next build re-fetches exactly that one)",
      h.calls["schema"] == 1 and h.calls["pct"] == 0, dict(h.calls))

# 10. the per-build cap keeps the MOST-PLAYED games (collectors own 40k)
BIG = {"response": {"games": [
    {"appid": i, "name": f"G{i}", "has_community_visible_stats": True, "playtime_forever": i}
    for i in range(10)]}}
real_cap, S._MAX_FETCH_GAMES = S._MAX_FETCH_GAMES, 3
try:
    f = FakeSteam(owned=BIG)
    err, d = run_build(f)
finally:
    S._MAX_FETCH_GAMES = real_cap
meta = json.loads((d / "meta.json").read_text()) if err is None else {}
unl = S.frames_from_dir(d)["player_unlocks"] if err is None else pd.DataFrame({"appid": []})
check("cap: only 3 games fetched, the 3 most-played (9, 8, 7)",
      err is None and f.calls["ach"] == 3 and sorted(set(unl["appid"])) == [7, 8, 9],
      f"{err!r} {dict(f.calls)}")
check("…meta.json records 7 games skipped by the cap", meta.get("over_cap") == 7, meta)

# 9. parquet holds exactly the contract columns + icon; the shared cache entry is trimmed
check("achievements.parquet = contract columns + icon (no Steam extras, no order cols)",
      list(ach_parquet.columns) == list(S.ACHIEVEMENTS_DTYPES) + ["icon"]
      and ach_parquet["icon"].iloc[0] == f"{ach_parquet['appid'].iloc[0]}/i.jpg",   # CDN prefix stripped
      f"{list(ach_parquet.columns)} {ach_parquet['icon'].iloc[0]!r}")
cached_schema = json.loads(cache.get(S._shared_key("schema", 9)) or "{}")
a = cached_schema.get("game", {}).get("availableGameStats", {}).get("achievements", [{}])[0]
check("shared schema cache trimmed to name/displayName/description/hidden/icon",
      set(a) == {"name", "displayName", "description", "hidden", "icon"}
      and "gameName" not in cached_schema.get("game", {}), a)

# ---- 24.7a: streaming build → parquet ----
# 11. rows come back in LIBRARY order + schema order, whatever order Steam answers in
import time as _t
class SlowFirst(FakeSteam):
    """Earlier games answer LATER, so arrival order is the reverse of library order."""
    def get_schema_for_game(self, appid):
        _t.sleep(0.02 * (5 - ORDER.index(appid)))
        out = super().get_schema_for_game(appid)
        out["game"]["availableGameStats"]["achievements"] = [
            {"name": f"A{j}", "displayName": f"{appid}-{j}"} for j in range(3)]
        return out
ORDER = [42, 7, 99, 3, 15]
f = SlowFirst(owned={"response": {"games": [{"appid": a, "name": f"G{a}", "has_community_visible_stats": True}
                                            for a in ORDER]}})
err, d = run_build(f)
names = list(S.frames_from_dir(d)["achievements"]["display_name"]) if err is None else []
check("row order = library order, then achievement order (not arrival order)",
      names == [f"{a}-{j}" for a in ORDER for j in range(3)], names[:6])

# 12. a schema with no global % (pct failed twice) still yields rows, rarity unknown
f = FakeSteam(owned=FLAGGED, fail_for={("pct", 2)})
err, d = run_build(f)
fr = S.frames_from_dir(d)["achievements"] if err is None else pd.DataFrame()
check("schema without global % → rows kept with unknown rarity",
      err is None and len(fr[fr["appid"] == 2]) == 1 and fr[fr["appid"] == 2]["rarity_pct"].isna().all())

# 12b. 24.12: a game whose schema has 0 achievements — Steam answers its unlock call with
# 500. That is "nothing to fetch", not a hole: no retry pass, not recorded as failed.
class EmptyGame(FakeSteam):
    def get_schema_for_game(self, appid):
        out = super().get_schema_for_game(appid)
        if appid == 2:
            out["game"]["availableGameStats"]["achievements"] = []
        return out
f = EmptyGame(owned=FLAGGED, fail_for={("ach", 2)})
err, d = run_build(f)
meta = json.loads((d / "meta.json").read_text()) if err is None else {}
check("0-achievement game: its failed unlock call isn't retried or recorded",
      err is None and f.calls["ach"] == f.calls["schema"] and meta.get("failed") == [],
      (err, dict(f.calls), meta.get("failed")))

# 13. rebuilding a legacy (JSON) snapshot leaves only the new files
tmp = Path(tempfile.mkdtemp()); (tmp / SID).mkdir()
for name in ("schemas.json", "achievements.json", "global_pct.json"):
    (tmp / SID / name).write_text("{}")
real_sd, real_client, real_storage = S.SNAPSHOT_DIR, S.steam_client, S.storage
S.SNAPSHOT_DIR, S.steam_client, S.storage = str(tmp), FakeSteam(owned=FLAGGED), NoStorage()
try:
    S.build_snapshot(SID)
finally:
    S.SNAPSHOT_DIR, S.steam_client, S.storage = real_sd, real_client, real_storage
check("rebuild of a legacy snapshot deletes its old JSON files",
      sorted(p.name for p in (tmp / SID).iterdir()) == sorted(S._SNAP_FILES),
      sorted(p.name for p in (tmp / SID).iterdir()))

# 15. rows split over MANY chunks still read back in library order
real_chunk, S._CHUNK_ROWS = S._CHUNK_ROWS, 2
try:
    f = SlowFirst(owned={"response": {"games": [{"appid": a, "name": f"G{a}", "has_community_visible_stats": True}
                                                for a in ORDER]}})
    err, d = run_build(f)
finally:
    S._CHUNK_ROWS = real_chunk
names = list(S.frames_from_dir(d)["achievements"]["display_name"]) if err is None else []
check("chunked writes (2 rows/chunk) keep library + achievement order",
      names == [f"{a}-{j}" for a in ORDER for j in range(3)], names[:6])

# 16. a FAILED build leaves no parquet and no .tmp behind (rows streamed during the fetch)
err, d = run_build(FakeSteam(fail_for={(k, a) for a in range(4) for k in ("schema", "ach", "pct")}))
left = sorted(p.name for p in d.iterdir()) if d.exists() else []
check("failed build: no parquet / .tmp files left behind",
      isinstance(err, S.SnapshotIncompleteError) and not any(n.endswith((".parquet", ".tmp")) for n in left), left)

# 14. icons come from the parquet column
real_sd = S.SNAPSHOT_DIR; S.SNAPSHOT_DIR = str(tmp)
try:
    icons = S.load_icons(SID)
finally:
    S.SNAPSHOT_DIR = real_sd
check("load_icons restores the full icon URL from the short parquet value",
      icons.get((0, "A1")) == f"{S._ICON_PREFIX}0/i.jpg", list(icons.items())[:2])
check("icon: non-Steam / empty values pass through unchanged",
      S._full_icon(S._short_icon("https://other.cdn/x.jpg")) == "https://other.cdn/x.jpg" and S._full_icon("") == "")

# ---- 24.7b: achievement ceiling — most-played games first, both files cut ----
class ThreeEach(FakeSteam):
    """Every game has 3 achievements (A0..A2); the player unlocked A0."""
    def get_schema_for_game(self, appid):
        self._maybe_fail("schema", appid)
        return {"game": {"availableGameStats": {"achievements": [
            {"name": f"A{i}", "displayName": f"{appid}-{i}", "icon": ""} for i in range(3)]}}}
    def get_player_achievements(self, sid, appid):
        self._maybe_fail("ach", appid)
        return {"playerstats": {"achievements": [{"apiname": f"A{i}", "achieved": int(i == 0), "unlocktime": 5} for i in range(3)]}}
    def get_global_achievement_pct(self, appid):
        self._maybe_fail("pct", appid)
        return {"achievementpercentages": {"achievements": [{"name": f"A{i}", "percent": 10.0} for i in range(3)]}}

PLAY = {0: 50, 1: 900, 2: 10, 3: 700, 4: 0, 5: 300}          # most-played: 1, 3, 5, 0, 2, 4
ceil_owned = {"response": {"games": [{"appid": a, "name": f"G{a}", "playtime_forever": PLAY[a],
                                      "has_community_visible_stats": True} for a in range(6)]}}
real_max = S._MAX_ACHIEVEMENTS
try:
    S._MAX_ACHIEVEMENTS = 8                                   # fits 2 games (6); the 3rd would make 9
    err, d = run_build(ThreeEach(owned=ceil_owned))
    fr = S.frames_from_dir(d) if err is None else None
    meta = json.loads((d / "meta.json").read_text()) if err is None else {}
    S._MAX_ACHIEVEMENTS = 18                                  # exactly fits all 18
    err2, d2 = run_build(ThreeEach(owned=ceil_owned))
    meta2 = json.loads((d2 / "meta.json").read_text()) if err2 is None else {}
finally:
    S._MAX_ACHIEVEMENTS = real_max
check("ceiling: keeps the most-played games (1, 3), in library order, cut from BOTH files",
      err is None and list(fr["achievements"]["appid"]) == [1, 1, 1, 3, 3, 3]
      and list(fr["player_unlocks"]["appid"]) == [1, 1, 1, 3, 3, 3]
      and list(fr["achievements"]["display_name"]) == ["1-0", "1-1", "1-2", "3-0", "3-1", "3-2"],
      f"{err!r} {list(fr['achievements']['appid']) if fr else None}")
check("ceiling: games list untouched; meta records 4 games / 12 achievements cut",
      err is None and len(fr["games"]) == 6 and meta.get("ceiling_dropped_games") == 4
      and meta.get("ceiling_dropped_achievements") == 12, meta)
check("ceiling: a library that exactly fits is not cut", err2 is None and meta2.get("ceiling_dropped_games") == 0, meta2)

# ---- slice-sort == full sort, for shuffled arrival + uneven games + tiny chunks ----
import random  # noqa: E402
rnd, sd = random.Random(3), Path(tempfile.mkdtemp())
real_chunk = S._CHUNK_ROWS
try:
    for trial, chunk in enumerate((1, 3, 7, 50)):
        S._CHUNK_ROWS = chunk
        sink = S._Sink(sd / f"t{trial}.parquet", S.PLAYER_UNLOCKS_DTYPES)
        games = [(g, rnd.randint(0, 9)) for g in range(40)]          # some games have 0 rows
        rnd.shuffle(games)
        for g, n in games:
            for i in range(n):
                for k, v in zip(("_g", "_i", "appid", "api_name", "achieved", "unlock_time"),
                                (g, i, 1000 + g, f"A{i}", i % 2 == 0, g * 100 + i)):
                    sink.cols[k].append(v)
            sink.maybe_flush()
        sink.finish()
        got = pd.read_parquet(sd / f"t{trial}.parquet")
        want = sorted((g, i) for g, n in games for i in range(n))
        ok = (list(zip(got["appid"] - 1000, got["unlock_time"] % 100)) == want
              and list(got.columns) == list(S.PLAYER_UNLOCKS_DTYPES)
              and not any(p.name.endswith(".tmp") for p in sd.iterdir()))
        if not ok:
            break
finally:
    S._CHUNK_ROWS = real_chunk
check("slice-sort: shuffled arrival, uneven games, chunk sizes 1/3/7/50 → exact library order", ok,
      f"chunk={chunk}")

# ---- 24.7a-2: the build runs in a child process ----------------------------
import subprocess, threading, time  # noqa: E402

def with_child(script):
    """Point _build_in_subprocess at a stand-in child running `script`."""
    real = S._child_cmd
    S._child_cmd = lambda sid: [sys.executable, "-u", "-c", script]
    return real

ticks = []
real = with_child("import sys; sys.stdin.read(); print('@@progress 1 2'); print('log line'); print('@@progress 2 2')")
try:
    S._build_in_subprocess(SID, progress_cb=lambda d, t: ticks.append((d, t)), owned={"response": {"games": []}})
    ok = ticks == [(1, 2), (2, 2)]
except Exception as e:
    ok = False; ticks.append(repr(e))
finally:
    S._child_cmd = real
check("child: progress lines drive progress_cb (the lock heartbeat)", ok, ticks)

# 24.11: a worker thread's log text can land on the same line as a progress line (print
# writes text and newline separately) → "@@progress 3 4  [fetch] …" killed real builds.
ticks = []
real = with_child("import sys; sys.stdin.read(); print('@@progress 3 4  [fetch] schema 1 failed: x')")
try:
    S._build_in_subprocess(SID, progress_cb=lambda d, t: ticks.append((d, t))); ok = ticks == [(3, 4)]
except Exception as e:
    ok = False; ticks.append(repr(e))
finally:
    S._child_cmd = real
check("child: a log fragment glued onto a progress line doesn't kill the build", ok, ticks)

class _W:
    def __init__(self): self.calls = []
    def write(self, s): self.calls.append(s)
    def flush(self): pass
_w, _so = _W(), sys.stdout
sys.stdout = _w
try:
    S._say("@@progress 1 2")
finally:
    sys.stdout = _so
check("child: each line is ONE write (text + newline), so threads can't split it",
      _w.calls == ["@@progress 1 2\n"], _w.calls)

import io, contextlib  # noqa: E402
_real_schema = S.steam_client.get_schema_for_game
def _boom(appid): raise RuntimeError("420 Client Error for url: https://api.steampowered.com/x?key=SECRETKEY123&appid=1")
S.steam_client.get_schema_for_game = _boom
_buf = io.StringIO()
try:
    with contextlib.redirect_stdout(_buf):
        S._fetch_one("schema", SID, 999999901)
finally:
    S.steam_client.get_schema_for_game = _real_schema
check("fetch failure log hides the Steam API key", "SECRETKEY123" not in _buf.getvalue() and "key=***" in _buf.getvalue(),
      _buf.getvalue().strip())

from data_layer import steam_client as _sc  # noqa: E402
check("Steam 420 ('slow down') is retried with backoff like 429", 420 in _sc._RETRY.status_forcelist,
      _sc._RETRY.status_forcelist)

real = with_child("import sys, json; sys.stdin.read(); print('@@error ' + json.dumps({'type': 'PrivateProfileError', 'msg': 'private!'})); sys.exit(1)")
try:
    S._build_in_subprocess(SID); err = None
except Exception as e:
    err = e
finally:
    S._child_cmd = real
check("child: its error comes back as the same exception type",
      isinstance(err, S.PrivateProfileError) and str(err) == "private!", repr(err))

real = with_child("import os; os._exit(137)")
try:
    S._build_in_subprocess(SID); err = None
except Exception as e:
    err = e
finally:
    S._child_cmd = real
check("child: dying without an error line (OOM kill) still fails loudly",
      isinstance(err, RuntimeError) and "137" in str(err), repr(err))

marker = Path(tempfile.mkdtemp()) / "killed_once"
real = with_child(f"import os, signal, sys, pathlib; sys.stdin.read(); m = pathlib.Path({str(marker)!r})\n"
                  "if not m.exists(): m.touch(); os.kill(os.getpid(), signal.SIGKILL)\nprint('@@progress 1 1')")
real_sleep, S.time.sleep = S.time.sleep, lambda s: None
ticks = []
try:
    S._build_child_retrying(SID, progress_cb=lambda d, t: ticks.append((d, t))); err = None
except Exception as e:
    err = e
finally:
    S._child_cmd = real; S.time.sleep = real_sleep
check("child: an OOM-killed build is retried once and then succeeds",
      err is None and marker.exists() and ticks == [(1, 1)], f"{err!r} {ticks}")
real = with_child("import os, signal, sys; sys.stdin.read(); os.kill(os.getpid(), signal.SIGKILL)")
real_sleep, S.time.sleep = S.time.sleep, lambda s: None
try:
    S._build_child_retrying(SID); err = None
except Exception as e:
    err = e
finally:
    S._child_cmd = real; S.time.sleep = real_sleep
check("child: killed twice → fails loudly (no endless retries)", isinstance(err, S.BuildProcessKilled), repr(err))

spawned = []
real_popen = subprocess.Popen
def tracking_popen(*a, **k):
    pr = real_popen(*a, **k); spawned.append(pr); return pr
S.subprocess.Popen = tracking_popen
real = with_child("import sys, time; sys.stdin.read(); print('@@progress 1 9', flush=True); time.sleep(60)")
t0 = time.time()
def hb(d, t): raise S.LockLostError("lost")
try:
    S._build_in_subprocess(SID, progress_cb=hb); err = None
except Exception as e:
    err = e
finally:
    S._child_cmd = real; S.subprocess.Popen = real_popen
check("child: a lost lock (heartbeat raises) kills the child at once",
      isinstance(err, S.LockLostError) and time.time() - t0 < 10 and spawned and spawned[0].poll() is not None,
      f"{err!r} {time.time() - t0:.1f}s")

# A REAL child: the actual _child_main + build_snapshot in a separate process,
# with Steam/storage stubbed inside it — proves files land and the parent sees them.
child_dir = Path(tempfile.mkdtemp())
script = f"""
from data_layer import snapshot as S
class Fake:
    def get_owned_games(self, sid): return {{"response": {{"games": [{{"appid": 1, "name": "G", "has_community_visible_stats": True}}]}}}}
    def get_schema_for_game(self, a): return {{"game": {{"availableGameStats": {{"achievements": [{{"name": "A1", "displayName": "First", "icon": S._ICON_PREFIX + "1/i.jpg"}}]}}}}}}
    def get_player_achievements(self, sid, a): return {{"playerstats": {{"achievements": [{{"apiname": "A1", "achieved": 1, "unlocktime": 5}}]}}}}
    def get_global_achievement_pct(self, a): return {{"achievementpercentages": {{"achievements": [{{"name": "A1", "percent": "12.5"}}]}}}}
class NoStorage:
    def using_supabase(self): return False
S.steam_client, S.storage, S.SNAPSHOT_DIR = Fake(), NoStorage(), {str(child_dir)!r}
S._child_main({SID!r})
"""
real = with_child(script); ticks = []
try:
    S._build_in_subprocess(SID, progress_cb=lambda d, t: ticks.append((d, t))); err = None
except Exception as e:
    err = e
finally:
    S._child_cmd = real
fr = S.frames_from_dir(child_dir / SID) if err is None else None
check("real child process: snapshot written, parent reads it, progress streamed",
      err is None and fr is not None and len(fr["achievements"]) == 1
      and fr["achievements"]["rarity_pct"].iloc[0] == 12.5 and ticks and ticks[-1][0] == ticks[-1][1] == 3,
      f"{err!r} ticks={ticks[-2:]}")

# One big build at a time; small ones never wait; a queued big build heartbeats.
live, peak, beats = [0], [0], []
lk = threading.Lock()
def fake_build(sid, cb=None, owned=None):
    with lk:
        live[0] += 1; peak[0] = max(peak[0], live[0])
    time.sleep(0.6)
    with lk:
        live[0] -= 1
real_bis = S._build_in_subprocess
S._build_in_subprocess = fake_build
def owned_of(n): return {"response": {"games": [{"appid": i, "has_community_visible_stats": True} for i in range(n)]}}
try:
    big = [threading.Thread(target=S._run_build_process, args=(f"b{i}",),
                            kwargs={"owned": owned_of(S._BIG_BUILD_GAMES + 1), "progress_cb": lambda d, t: beats.append((d, t))})
           for i in range(2)]
    real_acquire = S._BIG_BUILD_SLOT.acquire
    S._BIG_BUILD_SLOT.acquire = lambda timeout=None: real_acquire(timeout=0.1)   # fast heartbeat for the test
    [t.start() for t in big]; [t.join() for t in big]
    big_peak, peak[0] = peak[0], 0
    small = [threading.Thread(target=S._run_build_process, args=(f"s{i}",), kwargs={"owned": owned_of(3)}) for i in range(2)]
    [t.start() for t in small]; [t.join() for t in small]
finally:
    S._build_in_subprocess = real_bis; S._BIG_BUILD_SLOT.acquire = real_acquire
check("big builds run one at a time; the queued one heartbeats",
      big_peak == 1 and (0, 0) in beats, f"peak={big_peak} beats={beats[:3]}")
check("small builds don't wait for each other", peak[0] == 2, f"peak={peak[0]}")

# 24.16: each heartbeat = 2 Redis round trips (~0.22 s from the VPS). One per Steam
# call throttled a 6,000-call build to 56 min. Ticks are now ≤1/s; the last passes.
refreshes, seen = [], []
real_run, real_refresh = S._run_build_process, cache.refresh_lock
def burst(sid, progress_cb=None, owned=None):
    for d in range(1, 6001):
        progress_cb(d, 6000)
S._run_build_process = burst
cache.refresh_lock = lambda *a, **k: refreshes.append(1) or True
try:
    S._build_with_lock("76561190000000016", progress_cb=lambda d, t: seen.append(d))
finally:
    S._run_build_process, cache.refresh_lock = real_run, real_refresh
check("heartbeat is throttled (6,000 ticks -> a handful of Redis calls), last tick passes",
      len(refreshes) <= 3 and seen[-1] == 6000, f"refreshes={len(refreshes)} last={seen[-1:]}")

print()
p, t = sum(_results), len(_results)
print(f"  {p} passed, {t - p} failed")
sys.exit(0 if p == t else 1)
