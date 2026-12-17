"""Pure snapshot-directory → DataFrames loader.

Two on-disk formats (24.7a):
    parquet  — achievements.parquet + unlocks.parquet (+ owned_games.json for games).
               Written by every build since 24.7a; column files, read straight in.
    legacy   — schemas.json / achievements.json / global_pct.json (raw Steam JSON).
               Still read so snapshots built before 24.7a keep working until their
               weekly rebuild. Delete this path once no legacy snapshot is left.

Deliberately dependency-free: this module imports ONLY json, pathlib and pandas
(pandas pulls in pyarrow for parquet) — no config, no dotenv, no storage, no Steam
client. That is what lets the sandbox
runner (agent/_sandbox_runner.py) load a user's frames under a SCRUBBED
environment without ever touching secrets or object storage (Step 23.1). The
parent process hydrates the local snapshot dir first; the child only reads it.

Third, LOCAL-ONLY format (24.7b-2): achievements.arrow + unlocks.arrow, the same
frames as uncompressed Arrow IPC, written by the library child after every build
(write_mapped) and tagged with the snapshot version. frames_from_dir prefers them:
they're MEMORY-MAPPED, so text columns stay file pages (droppable page cache)
instead of process memory — a 400k-achievement profile costs ~15 MB of heap, not
~135 MB, in the API and in every sandbox child. Stale or missing → parquet/JSON.

snapshot.load_frames() delegates here, so the fixed 3-frame schema has exactly
one implementation:
    games          -> appid, name, playtime
    achievements   -> appid, api_name, display_name, description, rarity_pct, hidden
    player_unlocks -> appid, api_name, achieved, unlock_time
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pyarrow as pa   # pandas' parquet engine — installed with it

# pyarrow's default allocator on Linux (jemalloc) keeps freed memory: loading a
# 426k-achievement snapshot peaked at 522 MB → OOM in Render's 512 MB box; the
# system allocator peaks at 211 MB. Set here because the API AND the sandbox
# child both import this module before any parquet I/O (24.7a, measured in the image).
pa.set_memory_pool(pa.system_memory_pool())

# Column order AND dtype are part of the contract. The dtypes matter even for
# EMPTY frames: a column-less/object-typed empty `achieved` makes
# `pu[pu["achieved"]]` a COLUMN selection instead of a boolean mask (pandas
# treats an object Series as a list of labels) → a frame with no columns →
# KeyError: 'appid' downstream. That was the live 500 on zero-unlock profiles
# (2026-09-15 incident).
GAMES_DTYPES = {"appid": "int64", "name": "str", "playtime": "int64"}
ACHIEVEMENTS_DTYPES = {
    "appid": "int64", "api_name": "str", "display_name": "str", "description": "str",
    "rarity_pct": "float64", "hidden": "bool",
}
PLAYER_UNLOCKS_DTYPES = {"appid": "int64", "api_name": "str", "achieved": "bool", "unlock_time": "int64"}

GAMES_COLUMNS = list(GAMES_DTYPES)
ACHIEVEMENTS_COLUMNS = list(ACHIEVEMENTS_DTYPES)
PLAYER_UNLOCKS_COLUMNS = list(PLAYER_UNLOCKS_DTYPES)


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


ACHIEVEMENTS_PARQUET = "achievements.parquet"   # contract columns + "icon" (library only)
UNLOCKS_PARQUET = "unlocks.parquet"
ACHIEVEMENTS_ARROW, UNLOCKS_ARROW = "achievements.arrow", "unlocks.arrow"   # local, mapped

_ARROW_TYPES = {"int64": pa.int64(), "str": pa.large_string(), "float64": pa.float64(), "bool": pa.bool_()}
_ACH_ARROW_SCHEMA = pa.schema([(c, _ARROW_TYPES[t]) for c, t in ACHIEVEMENTS_DTYPES.items()]
                              + [("icon", pa.large_string())])
_UNL_ARROW_SCHEMA = pa.schema([(c, _ARROW_TYPES[t]) for c, t in PLAYER_UNLOCKS_DTYPES.items()])


def version_of(snap: Path | str) -> str | None:
    """The snapshot's build identity: owned_games.json's mtime (it's written LAST).
    snapshot.snapshot_version() is this, for a user's directory."""
    try:
        return str(int((Path(snap) / "owned_games.json").stat().st_mtime))
    except OSError:
        return None


def _typed(rows, dtypes: dict[str, str]) -> pd.DataFrame:
    """DataFrame with the contract's columns AND dtypes, empty or not. `rows` is a
    list of dicts or a DataFrame (extra columns are dropped). If Steam
    ever ships a value that can't be cast (e.g. a null playtime), keep the
    untyped frame rather than fail the whole profile — non-empty frames get the
    right natural dtypes anyway; the cast is what makes EMPTY frames correct."""
    df = pd.DataFrame(rows, columns=list(dtypes))
    if "rarity_pct" in df.columns:
        df["rarity_pct"] = pd.to_numeric(df["rarity_pct"], errors="coerce")
    try:
        return df.astype(dtypes)
    except (TypeError, ValueError):
        return df


def plain_title(name: str) -> str:
    """A title without the " [appid]" that tells duplicate titles apart (for web search)."""
    return re.sub(r" \[\d+\]", "", str(name))


def _games_frame(games_list: list[dict]) -> pd.DataFrame:
    """Titles are made unique: some libraries own two games with the SAME name (an
    original + its re-release: GTA III, Civ IV) and the AI picked one at random. The
    most-played copy keeps the plain title; the others get " [appid]" (24.12)."""
    df = _typed(
        [
            {
                "appid":    g["appid"],
                "name":     g.get("name", str(g["appid"])),
                "playtime": g.get("playtime_forever", 0) or 0,
            }
            for g in games_list
        ],
        GAMES_DTYPES,
    )
    dup = df["name"].duplicated(keep=False)
    if dup.any():
        by_play = df[dup].sort_values("playtime", ascending=False, kind="stable")
        later = by_play.index[by_play["name"].duplicated()]
        df.loc[later, "name"] = df.loc[later, "name"] + " [" + df.loc[later, "appid"].astype(str) + "]"
    return df


def _open_mapped(path: Path) -> pa.Table:
    return pa.ipc.open_file(pa.memory_map(str(path), "r")).read_all()


def open_current(path: Path, snap: Path) -> pa.Table | None:
    """A mapped Arrow file, if it exists and is tagged with `snap`'s CURRENT version."""
    version = version_of(snap)
    try:
        t = _open_mapped(path) if version else None
    except (OSError, pa.ArrowInvalid):
        return None
    return t if t is not None and (t.schema.metadata or {}).get(b"version") == version.encode() else None


def _mapped_tables(snap: Path) -> tuple[pa.Table, pa.Table] | None:
    ach, unl = open_current(snap / ACHIEVEMENTS_ARROW, snap), open_current(snap / UNLOCKS_ARROW, snap)
    return (ach, unl) if ach is not None and unl is not None else None


def _mapped(snap: Path) -> dict[str, pd.DataFrame] | None:
    """The memory-mapped frames, if both files exist and carry this snapshot's
    version; else None. Numeric columns are copied (small); strings stay mapped."""
    if (tables := _mapped_tables(snap)) is None:
        return None
    ach, unl = tables
    return {"achievements": ach.select(ACHIEVEMENTS_COLUMNS).to_pandas(),   # "icon" stays mapped
            "player_unlocks": unl.to_pandas()}


def _write_ipc(path: Path, schema: pa.Schema, batches) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with pa.OSFile(str(tmp), "wb") as sink, pa.ipc.new_file(sink, schema) as w:
        for b in batches:
            w.write_batch(b)
    tmp.replace(path)


def write_mapped(snap: Path | str, version: str) -> None:
    """Write achievements.arrow + unlocks.arrow for the snapshot in `snap`, tagged
    `version` (the caller reads it BEFORE this reads the data: a rebuild landing
    mid-way then leaves a mismatched tag → ignored, never wrong data). Parquet is
    streamed batch by batch, so this stays small even for the biggest libraries."""
    snap = Path(snap)
    meta = {b"version": version.encode()}
    ach_p, unl_p = snap / ACHIEVEMENTS_PARQUET, snap / UNLOCKS_PARQUET
    if ach_p.exists() and unl_p.exists():
        import pyarrow.parquet as pq
        for src, dst, schema in ((ach_p, ACHIEVEMENTS_ARROW, _ACH_ARROW_SCHEMA),
                                 (unl_p, UNLOCKS_ARROW, _UNL_ARROW_SCHEMA)):
            schema = schema.with_metadata(meta)
            pf = pq.ParquetFile(src)
            batches = (pa.RecordBatch.from_arrays([b.column(c).cast(schema.field(c).type)
                                                   for c in schema.names], schema=schema)
                       for b in pf.iter_batches(batch_size=50_000, columns=schema.names))
            _write_ipc(snap / dst, schema, batches)
        return
    f = frames_from_dir(snap)                 # legacy JSON (small, pre-24.7a profiles)
    ach = f["achievements"].assign(icon="")   # icons come from schemas.json for these
    for df, dst, schema in ((ach, ACHIEVEMENTS_ARROW, _ACH_ARROW_SCHEMA),
                            (f["player_unlocks"], UNLOCKS_ARROW, _UNL_ARROW_SCHEMA)):
        schema = schema.with_metadata(meta)
        _write_ipc(snap / dst, schema,
                   pa.Table.from_pandas(df, schema=schema, preserve_index=False).to_batches())


def merged(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """achievements LEFT JOIN the player's achieved/unlock_time on (appid, api_name)
    — exactly `ach.merge(pu[...], how="left")` with achieved filled False, but only
    the KEY columns go through the join, so the text columns (display_name,
    description) are never copied: with mapped frames they stay file pages."""
    ach, pu = frames["achievements"], frames["player_unlocks"]
    keys, cols = ["appid", "api_name"], ["appid", "api_name", "achieved", "unlock_time"]
    k = ach[keys].merge(pu[cols], on=keys, how="left")
    if len(k) == len(ach):
        m = ach.assign(achieved=k["achieved"].to_numpy(), unlock_time=k["unlock_time"].to_numpy())
    else:                                     # duplicate unlock rows repeat rows, like the plain join
        m = ach.merge(pu[cols], on=keys, how="left")
    m["achieved"] = m["achieved"].fillna(False).astype(bool)
    return m


def frames_from_dir(snap: Path | str) -> dict[str, pd.DataFrame]:
    """Build the three frames from `snap`: the mapped files when fresh, else
    parquet, else the legacy JSON. Missing files yield empty, correctly-typed
    frames (explicit columns — an empty library must not produce a column-less
    DataFrame)."""
    snap = Path(snap)
    raw_owned = _read_json(snap / "owned_games.json")
    games_list = raw_owned.get("response", {}).get("games", [])

    if (mapped := _mapped(snap)) is not None:
        return {"games": _games_frame(games_list), **mapped}

    ach_p, unl_p = snap / ACHIEVEMENTS_PARQUET, snap / UNLOCKS_PARQUET
    if ach_p.exists() and unl_p.exists():
        return {
            "games":          _games_frame(games_list),
            "achievements":   _typed(pd.read_parquet(ach_p, columns=ACHIEVEMENTS_COLUMNS),
                                     ACHIEVEMENTS_DTYPES),   # "icon" stays on disk
            "player_unlocks": _typed(pd.read_parquet(unl_p, columns=PLAYER_UNLOCKS_COLUMNS),
                                     PLAYER_UNLOCKS_DTYPES),
        }

    # ---- legacy JSON snapshot (pre-24.7a) ----
    schemas = _read_json(snap / "schemas.json")
    ach_data = _read_json(snap / "achievements.json")
    pct_data = _read_json(snap / "global_pct.json")

    games_df = _games_frame(games_list)

    ach_rows: list[dict] = []
    unlock_rows: list[dict] = []

    for game in games_list:
        appid = game["appid"]
        appid_str = str(appid)

        ach_list = (
            schemas.get(appid_str, {})
                   .get("game", {})
                   .get("availableGameStats", {})
                   .get("achievements", [])
        )

        pct_map = {
            a["name"]: a["percent"]
            for a in pct_data.get(appid_str, {})
                             .get("achievementpercentages", {})
                             .get("achievements", [])
        }

        for a in ach_list:
            ach_rows.append({
                "appid":        appid,
                "api_name":     a.get("name", ""),
                "display_name": a.get("displayName", ""),
                "description":  a.get("description", ""),
                "rarity_pct":   pct_map.get(a.get("name", ""), None),
                "hidden":       bool(a.get("hidden", 0)),
            })

        player_list = (
            ach_data.get(appid_str, {})
                    .get("playerstats", {})
                    .get("achievements", [])
        )

        for a in player_list:
            unlock_rows.append({
                "appid":       appid,
                "api_name":    a.get("apiname", ""),
                "achieved":    bool(a.get("achieved", 0)),
                "unlock_time": a.get("unlocktime", 0) or 0,
            })

    return {
        "games":          games_df,
        "achievements":   _typed(ach_rows, ACHIEVEMENTS_DTYPES),
        "player_unlocks": _typed(unlock_rows, PLAYER_UNLOCKS_DTYPES),
    }
