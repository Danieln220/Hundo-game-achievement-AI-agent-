"""Fetch a user's Steam data, cache it, and load it into DataFrames.

Multi-user: each user's snapshot lives in its own dir, keyed by SteamID64:
    data/snapshot/<steam_id>/achievements.parquet  achievement rows (+ icon column)
    data/snapshot/<steam_id>/unlocks.parquet       the player's unlock rows
    data/snapshot/<steam_id>/meta.json             build provenance
    data/snapshot/<steam_id>/owned_games.json      GetOwnedGames — readiness marker
Snapshots built before 24.7a hold raw Steam JSON instead (schemas.json /
achievements.json / global_pct.json); frames.py still reads those.

Build against a frozen snapshot: reproducible runs, stable eval, no API hammering.
A legacy flat layout (files directly under data/snapshot/) is still honoured for
the default STEAM_ID so the existing eval keeps working untouched.
"""
import itertools
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from config import SNAPSHOT_DIR, STEAM_ID, SNAPSHOT_LOCK_TTL, SNAPSHOT_WAIT_MAX
from . import steam_client
from . import storage
from . import cache
from .frames import (frames_from_dir, version_of, ACHIEVEMENTS_PARQUET, UNLOCKS_PARQUET,
                     ACHIEVEMENTS_DTYPES, PLAYER_UNLOCKS_DTYPES)

# Bounded so we fetch fast without tripping Steam's rate limits. Each game needs
# 3 calls, so a big library = hundreds of calls; more workers = shorter wall time.
_FETCH_WORKERS = 16

# The files that make up one user's snapshot. data/snapshot/<id>/ is the
# local cache; in Supabase mode it also mirrors to the "snapshots" bucket under
# the same <id>/<file> key. The local dir is just a regenerable cache then.
# owned_games.json is LAST — it's the readiness marker (has_snapshot checks it),
# so it must be written/uploaded only after the per-game files exist (no
# half-built snapshot ever looks "ready" to a concurrent reader).
_SNAP_FILES = (ACHIEVEMENTS_PARQUET, UNLOCKS_PARQUET, "meta.json", "owned_games.json")
# Pre-24.7a raw-JSON snapshot files: still hydrated + read (frames.py) so old
# snapshots keep working; deleted when that user's snapshot is rebuilt.
# ponytail: remove once no legacy snapshot is left (~a month after deploy).
_LEGACY_FILES = ("schemas.json", "achievements.json", "global_pct.json")

# A build that lost more than this share of its per-game calls (after a retry
# pass) is INCOMPLETE — we fail it instead of freezing the gaps into a snapshot
# that then looks "ready" for SNAPSHOT_TTL_DAYS (23.3a). Below the threshold the
# few failures are recorded in meta.json and re-fetched on the next build.
_MAX_FAILED_SHARE = 0.10

# A game's achievement schema + global unlock % belong to the GAME, not the
# player, so one fetch serves every user who owns it (24.1). Shared via Redis
# (in-memory in dev); only the player's own unlocks are fetched per user.
# Global % may be up to 3 days old — rarity barely moves day to day.
_SHARED_TTL = {"schema": 14 * 86400, "pct": 3 * 86400}
_SCHEMA_FIELDS = ("name", "displayName", "description", "hidden", "icon")

# Hard ceiling on games fetched per build: collectors own 10,000–40,000 games and
# ONE such build could spend most of the 100k/day Steam key. The most-played games
# are kept (unplayed games have no unlocks to show).
# ponytail: playtime-ranked cut; a profile with hidden playtime gets an arbitrary
# 2,000 — revisit if real hunters hit the cap.
_MAX_FETCH_GAMES = 2000


def _shared_key(kind: str, appid: int) -> str:
    return f"game:{kind}:v1:{appid}"


def _trim_schema(schema: dict) -> dict:
    """Keep only the fields frames.py / library.py read, in the same nested shape
    (keeps the shared cache and the per-user schemas.json small)."""
    achs = ((schema.get("game") or {}).get("availableGameStats") or {}).get("achievements") or []
    return {"game": {"availableGameStats": {"achievements": [
        {k: a[k] for k in _SCHEMA_FIELDS if k in a} for a in achs]}}}


def _snap_key(steam_id: str, fname: str) -> str:
    return f"{steam_id}/{fname}"


def _upload_snapshot(steam_id: str) -> None:
    """Mirror the locally-built snapshot up to object storage (Supabase mode),
    then drop any pre-24.7a JSON files the bucket still holds for this user."""
    out = _user_dir(steam_id)
    for f in _SNAP_FILES:
        p = out / f
        if p.exists():
            storage.put("snapshots", _snap_key(steam_id, f), p.read_bytes(),
                        content_type="application/json" if f.endswith(".json")
                        else "application/octet-stream")
    for f in _LEGACY_FILES:
        key = _snap_key(steam_id, f)
        try:
            if storage.exists("snapshots", key):
                storage.delete("snapshots", key)
        except Exception:
            pass


def _ensure_local_cache(steam_id: str) -> None:
    """In Supabase mode, hydrate the local cache dir from the bucket if it's empty
    (e.g. a fresh container). No-op locally or when nothing is stored remotely."""
    if not storage.using_supabase():
        return
    out = _user_dir(steam_id)
    if (out / "owned_games.json").exists():
        return  # already cached on this instance
    if not storage.exists("snapshots", _snap_key(steam_id, "owned_games.json")):
        return  # nothing stored remotely yet
    out.mkdir(parents=True, exist_ok=True)
    for f in _SNAP_FILES + _LEGACY_FILES:
        key = _snap_key(steam_id, f)
        if storage.exists("snapshots", key):
            (out / f).write_bytes(storage.get("snapshots", key))

# A snapshot older than this is considered stale and rebuilt by ensure_snapshot
# when a max_age is requested. Keeps cached data fresh without piling up forever.
DEFAULT_MAX_AGE_DAYS = 7


# Every achievement icon Steam returns starts with this (100% of a 426k-achievement
# library). Parquet stores only the rest — the icon column was the build's biggest
# (~135 MB of the final sort for that library); load_icons() puts it back.
_ICON_PREFIX = "https://steamcdn-a.akamaihd.net/steamcommunity/public/images/apps/"


def _short_icon(url: str) -> str:
    return url[len(_ICON_PREFIX):] if url.startswith(_ICON_PREFIX) else url


def _full_icon(v: str) -> str:
    return _ICON_PREFIX + v if v and "://" not in v else v


def load_icons(steam_id: str = STEAM_ID) -> dict:
    """{(appid, api_name): icon_url} for the library view. Icons are NOT part of
    the agent's fixed 3-frame contract, so they're a separate read: the "icon"
    column of achievements.parquet, or the raw schema of a legacy snapshot.
    Hydrates the local cache first (Supabase mode)."""
    _ensure_local_cache(str(steam_id))
    snap = _resolve_snapshot_dir(str(steam_id))
    p = snap / ACHIEVEMENTS_PARQUET
    if p.exists():
        df = pd.read_parquet(p, columns=["appid", "api_name", "icon"])
        return dict(zip(zip(df["appid"].astype(int), df["api_name"]), map(_full_icon, df["icon"])))
    out = {}
    legacy = snap / "schemas.json"
    for appid_str, sch in (json.loads(legacy.read_text()) if legacy.exists() else {}).items():
        try:
            appid = int(appid_str)
        except (TypeError, ValueError):
            continue
        for a in sch.get("game", {}).get("availableGameStats", {}).get("achievements", []):
            out[(appid, a.get("name", ""))] = a.get("icon", "")
    return out


PRIVATE_PROFILE_MSG = (
    "This Steam profile is private. Set 'Game details' to Public in "
    "Steam → Profile → Privacy Settings, then try again."
)


class PrivateProfileError(RuntimeError):
    """Raised when a profile is private / friends-only and exposes no games."""


def is_private_owned_payload(owned: dict) -> bool:
    """True if a GetOwnedGames payload is the empty-response shape Steam returns
    for private / friends-only profiles (no 'games' key at all). Used by the API
    to reject a private profile UP-FRONT instead of starting a build."""
    return owned.get("response", {}).get("games") is None


def _user_dir(steam_id: str) -> Path:
    return Path(SNAPSHOT_DIR) / str(steam_id)


def _resolve_snapshot_dir(steam_id: str) -> Path:
    """Where THIS user's snapshot lives. Prefer the per-user dir; fall back to
    the legacy flat layout for the configured default user."""
    user_dir = _user_dir(steam_id)
    if user_dir.exists():
        return user_dir
    base = Path(SNAPSHOT_DIR)
    if str(steam_id) == str(STEAM_ID) and (base / "owned_games.json").exists():
        return base  # legacy flat snapshot
    return user_dir  # may not exist yet → load_frames returns empty frames


def has_snapshot(steam_id: str = STEAM_ID) -> bool:
    """True if a usable snapshot already exists for this user (local cache or, in
    Supabase mode, the object store)."""
    if (_resolve_snapshot_dir(steam_id) / "owned_games.json").exists():
        return True
    if storage.using_supabase():
        return storage.exists("snapshots", _snap_key(str(steam_id), "owned_games.json"))
    return False


def snapshot_version(steam_id: str = STEAM_ID) -> str | None:
    """Cheap identity of the CURRENT snapshot build (local marker mtime) — used to
    key the answer cache (19.4) so a rebuild invalidates it naturally. Local-only
    on purpose: no network on the /ask hot path. Before the local cache is
    hydrated (first request on a fresh instance) it returns None → caller just
    skips caching for that one request."""
    return version_of(_resolve_snapshot_dir(steam_id))


def snapshot_meta(steam_id: str = STEAM_ID) -> dict:
    """Build provenance for this user's snapshot (23.3a/b): {built_at, games,
    calls, failed}. Empty for snapshots built before meta.json existed — callers
    fall back to snapshot_age_days()."""
    p = _resolve_snapshot_dir(steam_id) / "meta.json"
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return {}


def snapshot_age_days(steam_id: str = STEAM_ID) -> float | None:
    """Age of this user's snapshot in days, or None if there is none."""
    marker = _resolve_snapshot_dir(steam_id) / "owned_games.json"
    if marker.exists():
        return (time.time() - marker.stat().st_mtime) / 86400
    if storage.using_supabase():
        ts = storage.updated_at("snapshots", _snap_key(str(steam_id), "owned_games.json"))
        if ts:
            return (time.time() - ts) / 86400
    return None


def clear_snapshot(steam_id: str = STEAM_ID) -> bool:
    """Delete a user's snapshot (local cache + object store). Returns True if
    something was removed. Never touches the legacy flat layout (which holds the
    default user's eval data)."""
    removed = False
    user_dir = _user_dir(steam_id)
    if user_dir.exists():
        shutil.rmtree(user_dir)
        removed = True
    if storage.using_supabase():
        for f in _SNAP_FILES + _LEGACY_FILES:
            if storage.exists("snapshots", _snap_key(str(steam_id), f)):
                try:
                    storage.delete("snapshots", _snap_key(str(steam_id), f))
                    removed = True
                except Exception:
                    pass
    return removed


class LockLostError(RuntimeError):
    """This build's lock was taken over by another build — stop and let it win."""


class SnapshotIncompleteError(RuntimeError):
    """Too many per-game Steam calls failed — the snapshot would have silent gaps."""


def _fetch_one(kind: str, steam_id: str, appid: int) -> tuple[str, int, dict, bool, bool]:
    """Fetch a single endpoint for one game. Tagged by `kind` so results can be
    regrouped after running through the thread pool. The 4th element is `ok`:
    False means the CALL FAILED (vs. a legitimately empty payload, e.g. a game
    with no achievements) — the caller counts those instead of silently keeping
    the gap (23.3a). The 5th is `cached`: served from the shared game cache
    without calling Steam (24.1). Failures are never cached."""
    key = _shared_key(kind, appid) if kind in _SHARED_TTL else None
    if key:
        hit = cache.get(key)
        if hit is not None:
            try:
                return kind, appid, json.loads(hit), True, True
            except ValueError:
                pass
    try:
        if kind == "schema":
            data = _trim_schema(steam_client.get_schema_for_game(appid))
        elif kind == "ach":
            data = steam_client.get_player_achievements(steam_id, appid)
        else:
            data = steam_client.get_global_achievement_pct(appid)
    except Exception as exc:
        msg = re.sub(r"key=[^&\s]+", "key=***", str(exc))[:160]   # the URL carries the Steam key
        _say(f"  [fetch] {kind} {appid} failed: {type(exc).__name__}: {msg}")
        return kind, appid, {}, False, False
    if key:
        cache.set(key, json.dumps(data, separators=(",", ":")), _SHARED_TTL[kind])
    return kind, appid, data, True, False


_ARROW = {"int64": pa.int64(), "str": pa.string(), "float64": pa.float64(), "bool": pa.bool_()}
_CHUNK_ROWS = 25_000   # rows held in Python before a chunk is written to disk


def _float(v):
    """Global % arrives as a number or a STRING ('31.1'); junk → null (NaN)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class _Sink:
    """One parquet file written in chunks (24.7a). Rows collect in column lists and
    every _CHUNK_ROWS they go to disk, so build memory stays flat however big the
    library is (holding all rows as Python objects peaked at ~650 MB for a
    426k-achievement hunter). Writes go to `<file>.tmp`; finish() renames it into
    place only after the build has passed its failure check, abort() deletes it —
    a failed rebuild never leaves half-written files beside the old snapshot.
    `_g`/`_i` (library position, position within the game) carry the deterministic
    order through the chunks (arrival order is random); finish() sorts on them and
    drops them, so the published file is in library → achievement order."""

    def __init__(self, path: Path, dtypes: dict):
        self.path, self.tmp = path, path.with_name(path.name + ".tmp")
        self.sorted = path.with_name(path.name + ".sorted.tmp")
        self.schema = pa.schema([(k, _ARROW[v]) for k, v in
                                 {"_g": "int64", "_i": "int64", **dtypes}.items()])
        self.cols = {k: [] for k in self.schema.names}
        self.writer = None

    def maybe_flush(self) -> None:
        if len(self.cols["_g"]) >= _CHUNK_ROWS:
            self._flush()

    def _flush(self) -> None:
        if not self.cols["_g"]:
            return
        if "rarity_pct" in self.cols:
            self.cols["rarity_pct"] = [_float(v) for v in self.cols["rarity_pct"]]
        table = pa.Table.from_pydict(self.cols, schema=self.schema)
        self.cols = {k: [] for k in self.schema.names}
        if self.writer is None:
            self.writer = pq.ParquetWriter(self.tmp, self.schema)
        self.writer.write_table(table)

    def finish(self, drop: list[int] | None = None) -> None:
        self._flush()
        if self.writer is None:                 # no rows at all: an empty, typed file
            self.writer = pq.ParquetWriter(self.tmp, self.schema)
        self.writer.close()
        self._sort_into_place(drop or [])

    def _sort_into_place(self, drop: list[int]) -> None:
        """Rows landed in ARRIVAL order; publish them in library order, ONCE, so
        readers (every sandbox spawn) just read (sorting on read: +75 MB per load).
        Never loads the whole table — that alone was +150–200 MB, the build's peak.
        Arrival is nearly in library order (work is queued that way) and one game's
        rows always sit in one chunk, so each output slice of ~_CHUNK_ROWS rows only
        reads the chunks whose _g range (parquet min/max stats) overlaps it.
        Memory: one slice + one chunk, whatever the library size."""
        f = pq.ParquetFile(self.tmp)
        g = f.read(columns=["_g"]).column(0).to_numpy()
        dropped = pa.array(drop, type=pa.int64())
        if drop:                                 # games cut by the achievement ceiling
            g = g[~np.isin(g, drop)]
        stats = [f.metadata.row_group(i).column(0).statistics for i in range(f.num_row_groups)]
        out_schema = pa.schema([fld for fld in self.schema if fld.name not in ("_g", "_i")])
        keys = [("_g", "ascending"), ("_i", "ascending")]
        with pq.ParquetWriter(self.sorted, out_schema) as w:
            if len(g):
                cum = np.cumsum(np.bincount(g))
                cuts = np.searchsorted(cum, np.arange(_CHUNK_ROWS, cum[-1], _CHUNK_ROWS)) + 1
                bounds = sorted({0, len(cum), *cuts.tolist()})
                for lo, hi in zip(bounds, bounds[1:]):
                    parts = []
                    for i, st in enumerate(stats):
                        if st.min < hi and st.max >= lo:
                            rg = f.read_row_group(i)
                            keep = pc.and_(pc.greater_equal(rg["_g"], lo), pc.less(rg["_g"], hi))
                            if drop:
                                keep = pc.and_(keep, pc.invert(pc.is_in(rg["_g"], value_set=dropped)))
                            parts.append(rg.filter(keep))
                    piece = pa.concat_tables(parts)
                    w.write_table(piece.take(pc.sort_indices(piece, sort_keys=keys))
                                  .drop_columns(["_g", "_i"]))
        del g, f
        self.tmp.unlink()
        self.sorted.replace(self.path)

    def abort(self) -> None:
        if self.writer is not None:
            self.writer.close()
        self.tmp.unlink(missing_ok=True)
        self.sorted.unlink(missing_ok=True)


# Most achievements one snapshot keeps (24.7b), filled with the MOST-PLAYED games
# first. Since 24.7b-2 the API and the sandbox read MEMORY-MAPPED frames (text stays
# page cache), so this is no longer what bounds a question. Prod image at 512 MB,
# realistic text, worst moment = sandbox + fast-path + audit + 8 card queries at
# once, or two hunters' sandboxes at once: 426k (biggest real hunter) → 417–440 MB
# anon, 500k → 439 MB, no OOM kills. 450k keeps ~70 MB of headroom for the rest.
_MAX_ACHIEVEMENTS = 450_000


class _Rows:
    """Turns each game's Steam payload into rows the moment it arrives (then the
    payload is dropped). A game's achievement rows need BOTH its schema and its
    global %, so whichever arrives first waits in `pending` until its pair does."""

    def __init__(self, appids: list[int], out: Path, playtime: dict | None = None):
        self.pos = {a: i for i, a in enumerate(appids)}
        self.playtime = playtime or {}
        self.counts: dict[int, int] = {}       # appid → achievement rows (for the ceiling)
        self.dropped = (0, 0)                  # (games, achievements) cut by the ceiling
        self.ach = _Sink(out / ACHIEVEMENTS_PARQUET, {**ACHIEVEMENTS_DTYPES, "icon": "str"})
        self.unl = _Sink(out / UNLOCKS_PARQUET, PLAYER_UNLOCKS_DTYPES)
        self.pending: dict[int, dict] = {}
        self.empty: set[int] = set()           # games whose schema lists 0 achievements

    def add(self, kind: str, appid: int, data: dict) -> None:
        if kind == "ach":
            self._unlocks(appid, data)
            return
        if kind == "schema" and not ((((data or {}).get("game") or {}).get("availableGameStats") or {})
                                     .get("achievements")):
            self.empty.add(appid)
        p = self.pending.setdefault(appid, {})
        p[kind] = data
        if len(p) == 2:
            self._achievements(appid, self.pending.pop(appid))

    def _achievements(self, appid: int, p: dict) -> None:
        achs = (((p.get("schema") or {}).get("game") or {}).get("availableGameStats") or {}) \
            .get("achievements") or []
        pct = {a.get("name"): a.get("percent") for a in
               ((p.get("pct") or {}).get("achievementpercentages") or {}).get("achievements") or []}
        g, c = self.pos[appid], self.ach.cols
        self.counts[appid] = self.counts.get(appid, 0) + len(achs)
        for i, a in enumerate(achs):
            name = a.get("name", "")
            c["_g"].append(g); c["_i"].append(i); c["appid"].append(appid)
            c["api_name"].append(name)
            c["display_name"].append(a.get("displayName", ""))
            c["description"].append(a.get("description", ""))
            c["rarity_pct"].append(pct.get(name))
            c["hidden"].append(bool(a.get("hidden", 0)))
            c["icon"].append(_short_icon(a.get("icon", "")))
        self.ach.maybe_flush()

    def _unlocks(self, appid: int, data: dict) -> None:
        g, c = self.pos[appid], self.unl.cols
        for i, a in enumerate(((data or {}).get("playerstats") or {}).get("achievements") or []):
            c["_g"].append(g); c["_i"].append(i); c["appid"].append(appid)
            c["api_name"].append(a.get("apiname", ""))
            c["achieved"].append(bool(a.get("achieved", 0)))
            c["unlock_time"].append(a.get("unlocktime", 0) or 0)
        self.unl.maybe_flush()

    def finish(self) -> None:
        """Games whose schema or global % never arrived (failed twice): emit what
        exists — a schema without % gives rows with unknown rarity, a % without a
        schema gives nothing (the schema defines the achievements). Then publish."""
        for appid, p in self.pending.items():
            self._achievements(appid, p)
        self.pending = {}
        drop = self._over_ceiling()
        self.ach.finish(drop)
        self.unl.finish(drop)

    def _over_ceiling(self) -> list[int]:
        """Library positions of the games cut by _MAX_ACHIEVEMENTS: keep the
        most-played games until the next one wouldn't fit, drop the rest (both
        files). A prefix by playtime, so the UI can say "your N most-played"."""
        total = sum(self.counts.values())
        if total <= _MAX_ACHIEVEMENTS:
            return []
        used, drop = 0, []
        for a in sorted(self.counts, key=lambda a: (-(self.playtime.get(a) or 0), self.pos[a])):
            if drop or used + self.counts[a] > _MAX_ACHIEVEMENTS:
                drop.append(self.pos[a])
            else:
                used += self.counts[a]
        self.dropped = (len(drop), total - used)
        return drop

    def abort(self) -> None:
        self.ach.abort()
        self.unl.abort()


def build_snapshot(steam_id: str = STEAM_ID, progress_cb=None, owned: dict | None = None) -> None:
    """Fetch one user's Steam data concurrently and write the snapshot files
    (_SNAP_FILES) into data/snapshot/<steam_id>/. Raises PrivateProfileError if
    the profile is private.

    `progress_cb(done, total)` is called as calls complete, so a UI can show a
    live progress bar (total = games WITH achievements * 3 endpoints; shared-cache
    hits complete instantly).
    `owned` = an already-fetched GetOwnedGames payload (the API's up-front
    privacy check) so the build doesn't repeat that call."""
    steam_id = str(steam_id)
    out = _user_dir(steam_id)
    out.mkdir(parents=True, exist_ok=True)

    if owned is None:
        print(f"Fetching owned games for {steam_id}...")
        owned = steam_client.get_owned_games(steam_id)
    games = owned.get("response", {}).get("games")

    # A private/friends-only profile returns an empty response with no "games" key.
    if games is None:
        raise PrivateProfileError(PRIVATE_PROFILE_MSG)

    # Only games with achievements/stats need per-game calls (24.1): hunters own
    # 1,000+ games and most have none. Skipped games keep empty payloads — the same
    # thing a game without achievements produced before. Safety net: if Steam sends
    # the flag for NO game (format change), fetch everything as before.
    appids = [g["appid"] for g in games]
    fetch_games = [g for g in games if g.get("has_community_visible_stats")] or games
    over_cap = max(0, len(fetch_games) - _MAX_FETCH_GAMES)
    if over_cap:
        fetch_games = sorted(fetch_games, key=lambda g: g.get("playtime_forever") or 0,
                             reverse=True)[:_MAX_FETCH_GAMES]
    fetch_ids = [g["appid"] for g in fetch_games]
    print(f"Found {len(games)} games, {len(fetch_ids)} to fetch"
          f"{f' ({over_cap} least-played skipped by the cap)' if over_cap else ''}. "
          f"Fetching per-game data ({_FETCH_WORKERS} workers)...")

    # Flatten every (game, endpoint) into an independent unit so all calls — not
    # just one per game — share the worker pool. Big libraries finish far sooner.
    rows = _Rows(appids, out, playtime={g["appid"]: g.get("playtime_forever") or 0 for g in games})

    # Rows stream to <file>.tmp during the fetch; ANY failure (Steam, lost lock,
    # incomplete build) deletes them so a half-written snapshot never lands.
    try:
        work = [(kind, a) for a in fetch_ids for kind in ("schema", "ach", "pct")]
        total = len(work)
        done = 0
        cached_hits = 0

        failed: list[tuple[str, int]] = []
        with ThreadPoolExecutor(max_workers=_FETCH_WORKERS) as pool:
            # A finished Future holds its parsed Steam payload until it's turned into
            # rows. Keep only 2×workers in flight: with everything submitted at once,
            # fast responses (shared-cache hits, a slow 0.1-CPU main thread) piled up
            # unprocessed — the fetch phase swung 195 → 371 MB for a 426k library.
            todo, pending = iter(work), set()
            while True:
                for kind, a in itertools.islice(todo, 2 * _FETCH_WORKERS - len(pending)):
                    pending.add(pool.submit(_fetch_one, kind, steam_id, a))
                if not pending:
                    break
                finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                for fut in finished:
                    kind, appid, data, ok, cached = fut.result()
                    cached_hits += cached
                    if ok:
                        rows.add(kind, appid, data)
                    else:
                        failed.append((kind, appid))
                    done += 1
                    if progress_cb:
                        progress_cb(done, total)
                    if done % 30 == 0 or done == total:
                        print(f"  {done}/{total} calls done")
                del finished, fut, data

        # Steam answers the unlock call with 500 for a game that has no achievements —
        # nothing to fetch, so neither retried nor recorded as a hole (24.12).
        def real(fails):
            return [(k, a) for k, a in fails if not (k == "ach" and a in rows.empty)]
        failed = real(failed)

        # One retry pass over the failures (Steam 429s/5xx cluster in bursts; the
        # session already backed off, so a second try minutes later usually lands).
        if failed:
            print(f"  retrying {len(failed)} failed calls...")
            retry_work, failed = failed, []
            with ThreadPoolExecutor(max_workers=max(2, _FETCH_WORKERS // 4)) as pool:
                for kind, appid, data, ok, _ in pool.map(
                        lambda ka: _fetch_one(ka[0], steam_id, ka[1]), retry_work):
                    if ok:
                        rows.add(kind, appid, data)
                    else:
                        failed.append((kind, appid))
                    if progress_cb:
                        progress_cb(done, total)   # heartbeat the build lock
            failed = real(failed)                  # schemas that only arrived in the retry

        # Fail LOUDLY rather than store a snapshot with silent holes: a user whose
        # build half-failed would otherwise see wrong totals for SNAPSHOT_TTL_DAYS.
        if total and len(failed) / total > _MAX_FAILED_SHARE:
            raise SnapshotIncompleteError(
                f"{len(failed)} of {total} Steam calls failed ({len(failed) / total:.0%}) — "
                "Steam may be rate-limiting or down. Please try again in a few minutes."
            )
        if failed:
            print(f"  {len(failed)} calls still failing — recorded for the next build")

        rows.finish()
        ceiling_games, ceiling_achs = rows.dropped
    except BaseException:
        rows.abort()
        raise
    del rows
    for f in _LEGACY_FILES:                   # a rebuilt legacy snapshot drops its JSON
        (out / f).unlink(missing_ok=True)
    # Build provenance: which calls are still missing (re-fetched next build) and
    # how complete this snapshot is. Read by meta() / the /session "last updated".
    (out / "meta.json").write_text(json.dumps({
        "built_at": time.time(),
        "games": len(games),
        "calls": total,
        "cached": cached_hits,
        "over_cap": over_cap,
        "ceiling_dropped_games": ceiling_games,          # cut by _MAX_ACHIEVEMENTS
        "ceiling_dropped_achievements": ceiling_achs,
        "failed": [[k, a] for k, a in failed],
    }, indent=2))
    # owned_games.json is written LAST and is the readiness marker (has_snapshot
    # checks it). Writing it only after the per-game files exist prevents a
    # concurrent reader (e.g. /session/status polling) from seeing a half-built
    # snapshot as "ready".
    (out / "owned_games.json").write_text(json.dumps(owned, indent=2))

    if storage.using_supabase():
        _upload_snapshot(steam_id)
        print(f"Snapshot mirrored to object storage ({storage._SB_BUCKETS['snapshots']}/{steam_id}/)")

    print(f"Snapshot complete — {len(games)} games, {len(_SNAP_FILES)} files in {out}/")


# ---- the build runs in its OWN process (24.7a-2) ---------------------------
# glibc never hands a big build's freed memory back: after a 426k-achievement
# build the API process stayed at ~400 MB (of Render's 512) — fragmentation, not a
# leak — and the next sandbox child OOM-killed the box. A child process returns
# everything to the OS when it exits. Lock, heartbeat and status stay in the API;
# the child just runs build_snapshot() and reports over stdout.
_PROGRESS, _ERROR = "@@progress ", "@@error "


def _say(line: str) -> None:
    """One write per line. print() writes text and newline separately, so a worker
    thread's message could land inside a progress line and kill the build (24.11)."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
_CHILD_ERRORS = {c.__name__: c for c in (PrivateProfileError, SnapshotIncompleteError)}
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class BuildProcessKilled(RuntimeError):
    """The child died from a signal — on Render that's the OOM killer."""


def _child_cmd(steam_id: str) -> list[str]:
    return [sys.executable, "-u", "-m", "data_layer.snapshot", "--child", str(steam_id)]


def _build_in_subprocess(steam_id: str, progress_cb=None, owned: dict | None = None) -> None:
    """Run build_snapshot in a child. Progress lines feed progress_cb (the lock
    heartbeat — if it raises, e.g. LockLostError, the child is killed); other
    output is forwarded to our logs; the child's error comes back as the same
    exception type. The child inherits the env: it needs Steam/storage/Redis."""
    proc = subprocess.Popen(_child_cmd(steam_id), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", cwd=str(_PROJECT_ROOT))
    err = None
    try:
        proc.stdin.write(json.dumps(owned) if owned is not None else "")
        proc.stdin.close()
        for line in proc.stdout:
            if line.startswith(_PROGRESS):
                if progress_cb:
                    progress_cb(*map(int, line[len(_PROGRESS):].split()[:2]))
            elif line.startswith(_ERROR):
                err = json.loads(line[len(_ERROR):])
            else:
                print(line, end="")
        rc = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    if rc:
        if err:
            raise _CHILD_ERRORS.get(err["type"], RuntimeError)(err["msg"])
        raise (BuildProcessKilled if rc < 0 else RuntimeError)(
            f"The snapshot build process died (exit {rc}) — possibly out of memory.")


def _build_child_retrying(steam_id: str, progress_cb=None, owned: dict | None = None) -> None:
    """When memory runs out the kernel kills the LARGEST process — now the build
    child, not the API (24.7a-2). That happens only if a big build's peak meets a
    sandbox question (measured: 426k-achievement build + question, 512 MB). One
    retry turns that rare collision into a slightly slower build, not an error."""
    try:
        _build_in_subprocess(steam_id, progress_cb, owned)
    except BuildProcessKilled as e:
        print(f"  {e} — retrying once")
        time.sleep(5)
        _build_in_subprocess(steam_id, progress_cb, owned)


def _child_main(steam_id: str) -> None:
    """`python -m data_layer.snapshot --child <steam_id>`: owned payload (or
    nothing) on stdin, progress + error lines on stdout (see _build_in_subprocess)."""
    raw = sys.stdin.read()
    try:
        build_snapshot(steam_id, owned=json.loads(raw) if raw.strip() else None,
                       progress_cb=lambda d, t: _say(f"{_PROGRESS}{d} {t}"))
    except BaseException as e:   # noqa: BLE001 — report every failure to the parent
        _say(_ERROR + json.dumps({"type": type(e).__name__, "msg": str(e)}))
        sys.exit(1)


# Big builds take ~250 MB each even in a child; three hunters signing up at once
# would OOM the box. Small libraries never wait. ponytail: per-process semaphore —
# fine for one uvicorn worker; a Redis lock if the API ever runs several.
_BIG_BUILD_GAMES = 500            # games with achievements (a 426k-ach hunter: 1,859)
_BIG_BUILD_SLOT = threading.Semaphore(1)


def _games_to_fetch(steam_id: str, owned: dict | None) -> int | None:
    """Games with achievements, from the payload or the previous local snapshot."""
    if owned is None:
        try:
            owned = json.loads((_user_dir(steam_id) / "owned_games.json").read_text())
        except (OSError, ValueError):
            return None
    games = owned.get("response", {}).get("games") or []
    return sum(1 for g in games if g.get("has_community_visible_stats")) or len(games)


def _run_build_process(steam_id: str, progress_cb=None, owned: dict | None = None) -> None:
    n = _games_to_fetch(steam_id, owned)
    if n is not None and n <= _BIG_BUILD_GAMES:
        _build_child_retrying(steam_id, progress_cb, owned)
        return
    # Big (or unknown) library: one at a time. Heartbeat while queued so the
    # build lock doesn't expire and the UI shows we're alive.
    while not _BIG_BUILD_SLOT.acquire(timeout=5):
        if progress_cb:
            progress_cb(0, 0)
    try:
        _build_child_retrying(steam_id, progress_cb, owned)
    finally:
        _BIG_BUILD_SLOT.release()


def _build_with_lock(steam_id: str, progress_cb=None, owned: dict | None = None) -> None:
    """Build a snapshot under a distributed lock so two concurrent first-time
    visitors (or a retry) don't both fetch the whole library at once. If another
    worker holds the lock, wait for it to finish and reuse its result; only build
    ourselves if that build vanished (lock expired / failed)."""
    lock_key = f"lock:snap:{steam_id}"

    def _build_holding_lock(token: str) -> None:
        # Heartbeat the (short-TTL) lock on every progress tick so a LIVE build
        # keeps it, but a build that dies mid-flight lets it expire within
        # SNAPSHOT_LOCK_TTL — so a waiter/new request can take over quickly.
        # The heartbeat is OWNED (23.3c): if this build lost the lock (it stalled
        # past the TTL and another build took over) we stop instead of racing it
        # — two builds writing the same files is how half-built snapshots happen.
        lost = False
        last = 0.0

        def hb(done: int, total: int) -> None:
            nonlocal lost, last
            # At most one tick a second (the last always passes): a tick = 2 Redis
            # round trips (~0.22 s each from the VPS). Per-call ticks throttled a
            # 6,000-call build to the reader's pace: 56 min instead of ~2 (24.16).
            now = time.monotonic()
            if done < total and now - last < 1:
                return
            last = now
            if not lost and not cache.refresh_lock(lock_key, SNAPSHOT_LOCK_TTL, token):
                lost = True
                raise LockLostError(
                    "Another build took over this snapshot (this one stalled past "
                    f"{SNAPSHOT_LOCK_TTL}s)."
                )
            if progress_cb:
                progress_cb(done, total)
        try:
            _run_build_process(steam_id, progress_cb=hb, owned=owned)
        finally:
            cache.release_lock(lock_key, token)   # only if we still own it

    token = cache.acquire_lock(lock_key, ttl_seconds=SNAPSHOT_LOCK_TTL)
    if token:
        _build_holding_lock(token)
        return

    # Someone else is building — wait until their (heartbeated) lock clears, then
    # reuse it. has_snapshot alone isn't enough mid-build, so we wait on the LOCK.
    # If the holder dies, its lock expires (no heartbeat) and we take over.
    waited = 0
    while waited < SNAPSHOT_WAIT_MAX and cache.exists(lock_key):
        time.sleep(2)
        waited += 2
    if not has_snapshot(steam_id):
        token = cache.acquire_lock(lock_key, ttl_seconds=SNAPSHOT_LOCK_TTL)
        if token:
            _build_holding_lock(token)


def ensure_snapshot(
    steam_id: str = STEAM_ID,
    max_age_days: float | None = None,
    progress_cb=None,
    owned: dict | None = None,
    force: bool = False,
) -> None:
    """Build the snapshot if this user has none, or if `max_age_days` is given and
    the existing one is older than that. Otherwise reuse the cached snapshot.
    Builds run under a lock (see _build_with_lock) to avoid duplicate fetches.
    `owned` = a pre-fetched GetOwnedGames payload to reuse (see build_snapshot).
    `force` rebuilds even a fresh snapshot (the /session/refresh path)."""
    need_build = force or not has_snapshot(steam_id)
    if not need_build and max_age_days is not None:
        age = snapshot_age_days(steam_id)
        if age is not None and age > max_age_days:
            print(f"Snapshot is {age:.1f} days old (> {max_age_days}) — refreshing...")
            need_build = True
    if need_build:
        _build_with_lock(steam_id, progress_cb=progress_cb, owned=owned)


def local_snapshot_dir(steam_id: str = STEAM_ID) -> Path:
    """Hydrate this user's snapshot into the local cache (Supabase mode) and return
    the directory that holds it. This is the ONLY place the sandbox parent needs
    before spawning: the child (agent/_sandbox_runner.py) reads that directory via
    data_layer.frames and never touches object storage or config itself (23.1)."""
    _ensure_local_cache(str(steam_id))
    return _resolve_snapshot_dir(str(steam_id))


# ONE memory-heavy child at a time (24.7b): a sandbox run and each library child
# work over a user's full data (library children ~200 MB at 426k even with mapped
# frames — 24.7b-2). Two at once beside the API overflow Render's 512 MB. A run takes ~0.5 s at 1 CPU; on
# 0.1 CPU parallel runs only split the CPU anyway, so queueing costs little.
# ponytail: one global slot — size-aware slots if queueing ever shows in latency.
HEAVY_CHILD_SLOT = threading.Semaphore(1)


# Parsed frames per user, kept in-process (23.6d): even mapped, building the
# frames is ~0.5 s for a big library on Render's 0.1 CPU. Since 24.7b-2 they're
# MEMORY-MAPPED (frames.write_mapped, done by the library child after a build):
# text stays file pages, so an entry's heap is its numeric columns, ~35 B per
# achievement row (~15 MB for a 426k hunter). Bounded by those ROWS; least-
# recently-used goes first. Each entry is one user's own data — never served to
# anyone else. Frames are READ-ONLY by the agent; a rebuild bumps the version.
_FRAMES_CACHE: dict[str, tuple[str, dict, int]] = {}   # sid → (version, frames, achievement rows)
_FRAMES_LOCK = threading.Lock()
_FRAMES_BUDGET_ROWS = 1_500_000          # ≈ 50 MB of heap
_FRAMES_MAX_ENTRIES = 32                 # sanity cap for many tiny / empty profiles
# Without its mapped files a profile loads fully into the heap (~280 B/row). Only
# small ones may do that; a bigger one waits for the library child or fails.
_BIG_FRAMES_ROWS = 50_000


def _parquet_rows(snap_dir: Path) -> int:
    """Achievement rows from the parquet footer (no data read); 0 for legacy JSON."""
    try:
        return pq.ParquetFile(snap_dir / ACHIEVEMENTS_PARQUET).metadata.num_rows
    except Exception:
        return 0


def _evict_for(rows: int, key: str) -> None:
    """Drop least-recently-used entries (and `key`'s stale one) until `rows` more fit.
    Caller holds _FRAMES_LOCK."""
    _FRAMES_CACHE.pop(key, None)
    while _FRAMES_CACHE and (len(_FRAMES_CACHE) >= _FRAMES_MAX_ENTRIES or
                             sum(e[2] for e in _FRAMES_CACHE.values()) + rows > _FRAMES_BUDGET_ROWS):
        _FRAMES_CACHE.pop(next(iter(_FRAMES_CACHE)))


def _cached(key: str, version: str):
    with _FRAMES_LOCK:
        hit = _FRAMES_CACHE.get(key)
        if hit and hit[0] == version:
            _FRAMES_CACHE[key] = _FRAMES_CACHE.pop(key)   # most recently used → end
            return hit[1]
    return None


def load_frames(steam_id: str = STEAM_ID) -> dict[str, pd.DataFrame]:
    """Load this user's cached snapshot into the three frames the agent expects:
        games          -> appid, name, playtime
        achievements   -> appid, api_name, display_name, description, rarity_pct, hidden
        player_unlocks -> appid, api_name, achieved, unlock_time
    Returns empty (correctly-typed) frames if no snapshot exists for the user.
    Makes sure the memory-mapped files exist first (library.ensure_library — a
    no-op when fresh); the files→frames transform lives in data_layer.frames
    (dependency-free, shared with the sandbox runner). Cached — see _FRAMES_CACHE."""
    snap_dir = local_snapshot_dir(steam_id)
    version = snapshot_version(steam_id) or ""
    key = str(steam_id)
    if version and (hit := _cached(key, version)) is not None:
        return hit
    if version:
        from .library import ensure_library   # library imports this module
        try:
            ensure_library(steam_id)
        except Exception as exc:
            if _parquet_rows(snap_dir) > _BIG_FRAMES_ROWS:
                raise                         # too big to load into the heap instead
            print(f"[frames] mapped files unavailable for {key}, loading directly: {exc}")
    frames = frames_from_dir(snap_dir)
    rows = len(frames["achievements"])
    if version and rows <= _FRAMES_BUDGET_ROWS:
        with _FRAMES_LOCK:
            _evict_for(rows, key)
            _FRAMES_CACHE[key] = (version, frames, rows)
    return frames


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        _child_main(sys.argv[2])
    else:
        build_snapshot()
