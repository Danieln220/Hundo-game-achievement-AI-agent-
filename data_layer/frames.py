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

snapshot.load_frames() delegates here, so the fixed 3-frame schema has exactly
one implementation:
    games          -> appid, name, playtime
    achievements   -> appid, api_name, display_name, description, rarity_pct, hidden
    player_unlocks -> appid, api_name, achieved, unlock_time
"""
from __future__ import annotations

import json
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


def _games_frame(games_list: list[dict]) -> pd.DataFrame:
    return _typed(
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


def frames_from_dir(snap: Path | str) -> dict[str, pd.DataFrame]:
    """Build the three frames from the four snapshot JSON files in `snap`.
    Missing files yield empty, correctly-typed frames (explicit columns — an
    empty library must not produce a column-less DataFrame)."""
    snap = Path(snap)
    raw_owned = _read_json(snap / "owned_games.json")
    games_list = raw_owned.get("response", {}).get("games", [])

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
