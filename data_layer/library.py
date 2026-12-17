"""Build the "Trophy Case" library view (Step 17, Phase A).

A read-only transform over the user's snapshot into the shape the trophy-case UI
consumes — profile stats, every achievement as a card, per-game breakdowns, and a
few precomputed "curator" highlights (rarest / quick wins / closest / stalled /
beatable). Pure pandas over load_frames + the raw schema (for icons); no agent,
no network. Returns plain JSON-serializable types.

24.7b — big libraries: build_library() materialises every achievement as a card
TWICE (cards + per-game lists): 250 MB of JSON for a 426k-achievement hunter. The
paged replacement:
  * write_library_files() — run in a CHILD process (ensure_library) once per
    snapshot version — writes library.json (the summary: profile, per-game totals,
    curator, mix, flex, tier counts, the next-up game with its achievements) and
    cards.arrow (one row per achievement, library order, uncompressed Arrow IPC).
  * query_cards() / game_detail() read cards.arrow MEMORY-MAPPED: only the pages a
    query touches are read, and they're droppable page cache, not API heap.
Same numbers as build_library (eval/library_check.py compares them).
"""
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from .frames import (frames_from_dir, merged as merge_unlocks, write_mapped, _open_mapped,
                     open_current, _mapped_tables, ACHIEVEMENTS_PARQUET, ACHIEVEMENTS_ARROW)
from .snapshot import (load_frames, load_icons, local_snapshot_dir, snapshot_version,
                       HEAVY_CHILD_SLOT, _full_icon)

_RAREST_N = 6
_QUICK_N = 6
_STALLED_N = 6
_BEATABLE_N = 8


def _icon_map(steam_id: str) -> dict:
    """{(appid, api_name): icon_url} — parquet icon column or legacy raw schema."""
    return load_icons(steam_id)


def _pct(v) -> float | None:
    return round(float(v), 1) if pd.notna(v) else None


# Prototype's rarity thresholds (must match the UI's tierOf exactly).
def _tier(pct) -> str | None:
    if pct is None or pd.isna(pct):
        return None
    if pct < 5:
        return "ultra"
    if pct < 10:
        return "rare"
    if pct < 30:
        return "uncommon"
    return "common"


def header_stats(frames: dict[str, pd.DataFrame]) -> dict:
    """Headline numbers for the session header: games, unlocked, total, perfect.
    Pure function over the 3 frames (testable without the API/Steam); relies on
    the frames' dtype contract — an untyped empty `achieved` column would turn
    the boolean mask below into a column selection (the 2026-09-15 500)."""
    ach, pu, games = frames["achievements"], frames["player_unlocks"], frames["games"]
    total_per = ach.groupby("appid").size()
    unlocked_per = (
        pu["appid"][pu["achieved"].astype(bool)].value_counts()
          .reindex(total_per.index, fill_value=0)
    )
    return {
        "games": int(len(games)),
        "unlocked": int(pu["achieved"].astype(bool).sum()),
        "total": int(len(ach)),
        "perfect": int(((unlocked_per == total_per) & (total_per > 0)).sum()),
    }


def build_library(steam_id: str) -> dict:
    frames = load_frames(steam_id)
    games, ach, pu = frames["games"], frames["achievements"], frames["player_unlocks"]
    icons = _icon_map(steam_id)
    gname = dict(zip(games["appid"], games["name"]))
    gplay = dict(zip(games["appid"], games.get("playtime", pd.Series(dtype="int64"))))

    # Join schema achievements with the player's unlock status.
    merged = merge_unlocks(frames)
    merged["unlock_time"] = merged["unlock_time"].fillna(0).astype("int64")

    def _ach(row) -> dict:
        return {
            "name": row.display_name or row.api_name,
            "desc": row.description or "",  # show real descriptions (completion tool — spoilers welcome)
            "game": gname.get(row.appid, str(row.appid)),
            "icon": icons.get((row.appid, row.api_name), ""),
            "pct": _pct(row.rarity_pct),
            "achieved": bool(row.achieved),
            "t": int(row.unlock_time) if row.achieved and row.unlock_time else None,
            "hidden": bool(row.hidden),
        }

    cards = [_ach(r) for r in merged.itertuples(index=False)]

    # Per-game breakdown.
    games_out = []
    for appid, grp in merged.groupby("appid"):
        total = int(len(grp))
        if total == 0:
            continue
        unlocked = int(grp["achieved"].sum())
        achs = [_ach(r) for r in grp.itertuples(index=False)]
        avg_global = grp["rarity_pct"].mean()
        games_out.append({
            "game": gname.get(appid, str(appid)),
            "app": int(appid),
            "total": total,
            "unlocked": unlocked,
            "pct": round(unlocked / total * 100, 1),
            "avg": _pct(avg_global) or 0,
            "play": int(round((gplay.get(appid, 0) or 0) / 60)),  # minutes → hours
            "achievements": achs,
        })
    games_out.sort(key=lambda g: (g["pct"], g["unlocked"]), reverse=True)

    # Profile headline.
    games_with_ach = len(games_out)
    started = sum(1 for g in games_out if g["unlocked"] > 0)
    perfect = sum(1 for g in games_out if g["unlocked"] == g["total"])
    total_unlocked = int(merged["achieved"].sum())
    total_ach = int(len(merged))
    profile = {
        "name": "",  # filled by the API from the player summary
        "avatar": "",
        "gamesTotal": int(len(games)),
        "gamesWithAch": games_with_ach,
        "started": started,
        "perfect": perfect,
        "unlocked": total_unlocked,
        "total": total_ach,
        "overall": round(total_unlocked / total_ach * 100) if total_ach else 0,
    }

    curator = _curator(merged, games_out, gname)

    # Rarity mix of UNLOCKED achievements (collector profile bars).
    unlocked_cards = [c for c in cards if c["achieved"]]
    mix = {"common": 0, "uncommon": 0, "rare": 0, "ultra": 0}
    for c in unlocked_cards:
        t = _tier(c["pct"])
        if t:
            mix[t] += 1
    # Featured-flex: rarest unlocked, full card objects (rotated in the UI).
    flex = sorted((c for c in unlocked_cards if c["pct"] is not None),
                  key=lambda c: c["pct"])[:6]
    library = [g["game"] for g in games_out]

    return {"profile": profile, "cards": cards, "games": games_out,
            "curator": curator, "mix": mix, "flex": flex, "library": library}


def _curator(merged: pd.DataFrame, games_out: list[dict], gname: dict) -> dict:
    def tag(idx):   # rows picked by index: filtering whole rows would copy their text
        return [
            {"name": r.display_name or r.api_name, "game": gname.get(r.appid, str(r.appid)),
             "pct": _pct(r.rarity_pct)}
            for r in merged.loc[idx].itertuples(index=False)
        ]

    pct, got = merged["rarity_pct"], merged["achieved"]
    have = pct.notna()
    # Rarest unlocked = lowest global %.
    rarest = tag(pct[have & got].nsmallest(_RAREST_N).index)
    # Quick wins = locked achievements most players already have.
    quick = tag(pct[have & ~got].nlargest(_QUICK_N).index)

    started = [g for g in games_out if 0 < g["pct"] < 100]
    closest = None
    if started:
        c = max(started, key=lambda g: g["pct"])
        closest = {"game": c["game"], "pct": c["pct"], "remaining": c["total"] - c["unlocked"]}
    stalled = [{"game": g["game"], "pct": g["pct"]}
               for g in sorted(started, key=lambda g: g["unlocked"], reverse=True)[:_STALLED_N]]
    # Beatable = easiest games (highest avg global completion) you haven't finished.
    beatable = [
        {"game": g["game"], "total": g["total"], "userPct": g["pct"], "avg": g["avg"]}
        for g in sorted((g for g in games_out if g["pct"] < 100 and g["total"] >= 5),
                        key=lambda g: g["avg"], reverse=True)[:_BEATABLE_N]
    ]
    return {"rarest": rarest, "quick": quick, "closest": closest,
            "stalled": stalled, "beatable": beatable}


_META_RE = re.compile(r"\ball (the )?(achievements|trophies)\b", re.I)


def next_plan(lib: dict) -> dict | None:
    """The "next up" plan for a built library (17.12): the closest game to 100%
    (fallback: the most-complete unfinished game) with its LOCKED achievements
    easiest-first — highest global unlock rate first, unknown rarity last. The
    meta-achievement ("obtain all achievements") is split out: it unlocks with
    the rest, so it isn't something to chase. Names, descriptions and rarity
    only — small enough to cache and to ship to a landing page."""
    games = [g for g in lib.get("games", []) if g.get("total") and g["unlocked"] < g["total"]]
    if not games:
        return None
    closest = (lib.get("curator") or {}).get("closest")
    game = next((g for g in games if closest and g["game"] == closest["game"]), None)
    if game is None:
        game = max(games, key=lambda g: g["pct"])
    locked = [a for a in game["achievements"] if not a["achieved"]]
    meta = next((a for a in locked if _META_RE.search(a.get("desc") or "")), None)
    rest = sorted((a for a in locked if a is not meta),
                  key=lambda a: (a["pct"] is None, -(a["pct"] or 0)))
    item = lambda a: {"name": a["name"], "desc": a["desc"], "pct": a["pct"], "hidden": bool(a["hidden"])}
    return {
        "game": game["game"], "unlocked": game["unlocked"], "total": game["total"],
        "pct": round(float(game["pct"]), 1), "left": game["total"] - game["unlocked"],
        "locked": [item(a) for a in rest],
        "meta": item(meta) if meta else None,
    }


# ---- 24.7b: precomputed summary + paged cards ---------------------------------
LIBRARY_JSON, CARDS_ARROW = "library.json", "cards.arrow"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _ui_tier(pct) -> str:
    """The UI's tierOf (web/src/tcTheme.ts): unknown rarity counts as COMMON for
    the filter chips — unlike _tier(), which leaves it out of the rarity mix."""
    return _tier(pct) or "common"


def _icons_frame(snap: Path) -> pd.DataFrame:
    """(appid, api_name, icon) — parquet icon column (short form) or legacy schema."""
    p = snap / ACHIEVEMENTS_PARQUET
    if p.exists():
        df = pd.read_parquet(p, columns=["appid", "api_name", "icon"])
    else:
        legacy = snap / "schemas.json"
        rows = []
        for appid_str, sch in (json.loads(legacy.read_text()) if legacy.exists() else {}).items():
            try:
                appid = int(appid_str)
            except (TypeError, ValueError):
                continue
            for a in sch.get("game", {}).get("availableGameStats", {}).get("achievements", []):
                rows.append((appid, a.get("name", ""), a.get("icon", "")))
        df = pd.DataFrame(rows, columns=["appid", "api_name", "icon"])
    # dict(zip(...)) in the old path: the LAST duplicate key wins.
    return df.drop_duplicates(["appid", "api_name"], keep="last")


_S = pa.large_string()
_CARD_COLS = pa.schema([("appid", pa.int64()), ("game", _S), ("name", _S), ("desc", _S), ("icon", _S),
                        ("pct", pa.float64()), ("achieved", pa.bool_()), ("t", pa.int64()),
                        ("hidden", pa.bool_()), ("tier", _S), ("rp", pa.float64())])
# + precomputed for the API, so a request never rebuilds them over every row:
# rp = exact rarity (the agent's shapes; pct is rounded), ln/lg = lowercased name/game
# (search), o_<sort> = the row order of each sort (a permutation, not per-row data).
_CARDS_SCHEMA = pa.schema(list(_CARD_COLS) + [("ln", _S), ("lg", _S)]
                          + [(f"o_{k}", pa.int32()) for k in ("rare", "common", "recent")])
_CHUNK = 50_000


def _orders(merged: pd.DataFrame) -> dict[str, np.ndarray]:
    """Each sort's row order over ALL cards — TrophyCase's comparators as stable
    sort keys. A filtered page is this order restricted to the matching rows, which
    is exactly filter-then-stable-sort: no request ever sorts 400k rows again."""
    pct = merged["rarity_pct"].round(1).to_numpy(dtype=np.float64, na_value=np.nan)
    got = merged["achieved"].to_numpy(dtype=bool)
    ut = merged["unlock_time"].fillna(0).to_numpy(dtype=np.float64)
    keys = {"rare": np.where(np.isnan(pct), 101.0, pct),                # (a.pct ?? 101) - (b.pct ?? 101)
            "common": -np.where(np.isnan(pct), -1.0, pct),              # (b.pct ?? -1) - (a.pct ?? -1)
            "recent": -np.where(got, ut, -1.0)}                         # newest unlock first; locked last
    return {k: np.argsort(v, kind="stable").astype(np.int32) for k, v in keys.items()}


def _card_batches(snap: Path, merged: pd.DataFrame, games: pd.DataFrame, n_ach: int, schema: pa.Schema):
    """cards.arrow rows (one per achievement, library order, exactly the values
    build_library's card dicts carry), _CHUNK rows at a time so only a slice of
    the text is ever copied out of the mapped files."""
    orders = _orders(merged)
    gname = dict(zip(games["appid"], games["name"]))
    if (snap / ACHIEVEMENTS_PARQUET).exists() and len(merged) == n_ach:
        icons = _open_mapped(snap / ACHIEVEMENTS_ARROW)["icon"]       # row-aligned with merged
        icon_at = lambda lo, n: icons.slice(lo, n).to_pandas()
    else:                                     # legacy JSON (small) or repeated rows: join
        col = merged[["appid", "api_name"]].merge(_icons_frame(snap), on=["appid", "api_name"],
                                                  how="left")["icon"]
        icon_at = lambda lo, n: col.iloc[lo:lo + n]
    for lo in range(0, len(merged), _CHUNK):
        c = merged.iloc[lo:lo + _CHUNK]
        ut = c["unlock_time"].fillna(0).astype("int64")
        pct = c["rarity_pct"].round(1)
        name = c["display_name"].fillna("")
        df = pd.DataFrame({
            "appid": c["appid"].astype("int64"),
            "game": [gname.get(a, str(a)) for a in c["appid"]],
            "name": name.where(name != "", c["api_name"]),
            "desc": c["description"].fillna(""),
            "icon": icon_at(lo, len(c)).fillna("").to_numpy(),
            "pct": pct,
            "achieved": c["achieved"],
            "t": ut.where(c["achieved"] & (ut != 0)).astype("Int64"),
            "hidden": c["hidden"].astype(bool),
            "tier": [_ui_tier(v) for v in pct],
            "rp": c["rarity_pct"],
        })
        b = pa.RecordBatch.from_pandas(df, schema=_CARD_COLS, preserve_index=False)
        yield pa.RecordBatch.from_arrays(
            b.columns + [pc.utf8_lower(b.column("name")), pc.utf8_lower(b.column("game"))]
            + [pa.array(orders[k][lo:lo + len(c)]) for k in ("rare", "common", "recent")], schema=schema)


def _card_dicts(df: pd.DataFrame) -> list[dict]:
    """Card rows → the UI's card objects (same keys/values as build_library)."""
    return [{"name": r.name, "desc": r.desc, "game": r.game, "icon": _full_icon(r.icon or ""),
             "pct": None if pd.isna(r.pct) else float(r.pct), "achieved": bool(r.achieved),
             "t": None if pd.isna(r.t) else int(r.t), "hidden": bool(r.hidden)}
            for r in df.itertuples(index=False)]


def _summary(cards: pd.DataFrame, merged: pd.DataFrame, games: pd.DataFrame, meta: dict) -> dict:
    gname = dict(zip(games["appid"], games["name"]))
    gplay = dict(zip(games["appid"], games.get("playtime", pd.Series(dtype="int64"))))
    games_out = []
    for appid, grp in merged[["appid", "achieved", "rarity_pct"]].groupby("appid"):   # ascending appid, like build_library
        total = int(len(grp))
        if total == 0:
            continue
        unlocked = int(grp["achieved"].sum())
        games_out.append({
            "game": gname.get(appid, str(appid)), "app": int(appid), "total": total,
            "unlocked": unlocked, "pct": round(unlocked / total * 100, 1),
            "avg": _pct(grp["rarity_pct"].mean()) or 0,
            "play": int(round((gplay.get(appid, 0) or 0) / 60)),
        })
    games_out.sort(key=lambda g: (g["pct"], g["unlocked"]), reverse=True)

    total_unlocked, total_ach = int(merged["achieved"].sum()), int(len(merged))
    profile = {
        "name": "", "avatar": "",
        "gamesTotal": int(len(games)), "gamesWithAch": len(games_out),
        "started": sum(1 for g in games_out if g["unlocked"] > 0),
        "perfect": sum(1 for g in games_out if g["unlocked"] == g["total"]),
        "unlocked": total_unlocked, "total": total_ach,
        "overall": round(total_unlocked / total_ach * 100) if total_ach else 0,
        # The achievement ceiling (snapshot._MAX_ACHIEVEMENTS) cut these, if any.
        "ceiling": ({"games": meta["ceiling_dropped_games"],
                     "achievements": meta.get("ceiling_dropped_achievements", 0)}
                    if meta.get("ceiling_dropped_games") else None),
        # Games with achievements past the build's game cap (snapshot._MAX_FETCH_GAMES): never
        # fetched, so the totals above leave them out — the page must say so (24.12).
        "overCap": int(meta.get("over_cap") or 0),
    }
    # Narrow column sets everywhere: a row filter copies every column it keeps.
    curator = _curator(merged[["appid", "api_name", "display_name", "rarity_pct", "achieved"]],
                       games_out, gname)
    have = merged["rarity_pct"].notna()
    curator["quickCards"] = _card_dicts(cards.loc[
        merged.loc[have & ~merged["achieved"], "rarity_pct"].nlargest(_QUICK_N).index])

    upct = cards["pct"][cards["achieved"].to_numpy()]
    mix = {"common": 0, "uncommon": 0, "rare": 0, "ultra": 0}
    for t, n in upct.map(_tier).value_counts().items():
        mix[t] += int(n)
    flex = _card_dicts(cards.loc[upct.dropna().sort_values(kind="stable").head(6).index])
    tiers = {"all": int(len(cards)), **{k: 0 for k in ("ultra", "rare", "uncommon", "common")}}
    for t, n in cards["tier"].value_counts().items():
        tiers[t] = int(n)

    # The next-up game — same pick as the UI's pickNextGame / next_plan.
    nxt = None
    closest = curator.get("closest")
    by_name = next((g for g in games_out if closest and g["game"] == closest["game"]), None)
    if by_name and by_name["unlocked"] < by_name["total"]:
        nxt = by_name
    else:
        open_ = [g for g in games_out if g["total"] > 0 and g["unlocked"] < g["total"]]
        nxt = max(open_, key=lambda g: g["pct"]) if open_ else None
    if nxt:
        nxt = {**nxt, "achievements": _card_dicts(cards[cards["appid"] == nxt["app"]])}
    return {"profile": profile, "games": games_out, "curator": curator, "mix": mix,
            "flex": flex, "library": [g["game"] for g in games_out], "tiers": tiers, "next": nxt}


_FORMAT = 5   # library.json "format": 4 = mapped frames + cards with rp/ln/lg/o_* (24.7b-2);
              # 5 = duplicate game titles made unique (24.12) — old files regenerate


def write_library_files(snap: Path, version: str) -> None:
    """For the snapshot in `snap`: the memory-mapped frames, then cards.arrow, then
    library.json (atomic: tmp + rename each; library.json last — it carries the
    version and marks all of them fresh). Peak memory stays small: the frames are
    streamed out of parquet, then read back MAPPED, and cards go out in chunks."""
    snap = Path(snap)
    if _mapped_tables(snap) is None:          # normally already done by its own child
        write_mapped(snap, version)
    frames = frames_from_dir(snap)            # mapped now (unless a rebuild just landed)
    games = frames["games"]
    m = merge_unlocks(frames)
    schema = _CARDS_SCHEMA.with_metadata({b"version": version.encode()})
    tmp = snap / (CARDS_ARROW + ".tmp")
    with pa.OSFile(str(tmp), "wb") as sink, pa.ipc.new_file(sink, schema) as w:
        for b in _card_batches(snap, m, games, len(frames["achievements"]), schema):
            w.write_batch(b)
    tmp.replace(snap / CARDS_ARROW)
    meta = json.loads((snap / "meta.json").read_text()) if (snap / "meta.json").exists() else {}
    summary = _summary(_cards_table(snap).to_pandas(), m, games, meta)
    summary["version"], summary["format"] = version, _FORMAT
    tmp = snap / (LIBRARY_JSON + ".tmp")
    tmp.write_text(json.dumps(summary))
    tmp.replace(snap / LIBRARY_JSON)


class LibraryBusy(RuntimeError):
    """The heavy-child slot stayed busy too long to build the summary now."""


_LIB_LOCKS: dict[str, threading.Lock] = {}
_LIB_LOCKS_GUARD = threading.Lock()


def _fresh(snap: Path, version: str) -> bool:
    try:
        lib = json.loads((snap / LIBRARY_JSON).read_text())
        return bool(version) and (snap / CARDS_ARROW).exists() and \
            lib.get("version") == version and lib.get("format") == _FORMAT
    except (OSError, ValueError):
        return False


# A failed child (OOM-killed, crashed) is remembered per snapshot version, so every
# request in the next minutes gets a quick 503 instead of spawning another child
# into the same wall — the 512 MB gate saw 20 kills in a row from /library/cards.
_FAILED: dict[str, tuple[str, float]] = {}
_FAIL_TTL = 300


def _summarize_cmd(snap: Path, version: str, step: str = "--summarize") -> list[str]:
    return [sys.executable, "-m", "data_layer.library", step, str(snap), version]


def ensure_library(steam_id: str) -> Path:
    """The snapshot dir, with library.json + cards.arrow fresh for its version.
    Computed in a CHILD process (full data in memory, like a sandbox run) under
    HEAVY_CHILD_SLOT, so it never grows the API. Normally done right after a build;
    on demand for snapshots built before 24.7b-2 or after a server restart (the
    files are local-only). load_frames calls it too: it writes the mapped frames. ponytail: not mirrored to object storage — add if restarts make
    a hunter's first visit slow."""
    snap = local_snapshot_dir(steam_id).resolve()   # the child runs from the project root
    version = snapshot_version(steam_id) or ""
    if _fresh(snap, version):
        return snap
    with _LIB_LOCKS_GUARD:
        lock = _LIB_LOCKS.setdefault(str(steam_id), threading.Lock())
    with lock:
        if _fresh(snap, version):
            return snap
        failed = _FAILED.get(str(steam_id))
        if failed and failed[0] == version and time.time() - failed[1] < _FAIL_TTL:
            raise LibraryBusy("Your library couldn't be prepared just now — please try again in a few minutes.")
        if not HEAVY_CHILD_SLOT.acquire(timeout=120):
            raise LibraryBusy("The server is busy — please try again in a moment.")
        try:
            # Two children: reading parquet leaves ~100 MB resident in a process
            # (pyarrow), so the mapped files are written by one that then exits.
            for step in ("--mapped", "--summarize"):
                p = subprocess.run(_summarize_cmd(snap, version, step), cwd=str(_PROJECT_ROOT),
                                   capture_output=True, text=True, timeout=600)
                if p.returncode != 0:
                    break
        finally:
            HEAVY_CHILD_SLOT.release()
        if p.returncode != 0 or not _fresh(snap, version):
            _FAILED[str(steam_id)] = (version, time.time())
            raise RuntimeError(f"Couldn't prepare the library (exit {p.returncode}): {p.stderr.strip()[-300:]}")
    return snap


def read_summary(snap: Path) -> dict:
    return json.loads((Path(snap) / LIBRARY_JSON).read_text())


def _cards_table(snap: Path) -> pa.Table:
    """cards.arrow memory-mapped: zero-copy, pages read only when touched."""
    return pa.ipc.open_file(pa.memory_map(str(Path(snap) / CARDS_ARROW), "r")).read_all()


def merged_view(steam_id: str) -> pd.DataFrame | None:
    """achievements ⋈ the player's unlocks, as the agent's shapes read it
    (appid, display_name, rarity_pct, hidden, achieved, unlock_time) — straight
    from cards.arrow, where the join is precomputed: text stays mapped, so this
    costs ~11 MB for 426k rows instead of a ~90 MB join per request. None when
    cards.arrow isn't there for this snapshot version (callers join the frames).
    display_name falls back to api_name, like the cards; unlock_time is NaN when
    locked."""
    snap = local_snapshot_dir(steam_id)
    t = open_current(snap / CARDS_ARROW, snap)
    if t is None:
        return None
    return (t.select(["appid", "name", "rp", "hidden", "achieved", "t"]).to_pandas()
             .rename(columns={"name": "display_name", "rp": "rarity_pct", "t": "unlock_time"}))


_CARD_KEYS = ["name", "desc", "game", "icon", "pct", "achieved", "t", "hidden"]


def _rows(t: pa.Table, rows) -> pd.DataFrame:
    """Card rows by position, as slices: Table.take concatenates every chunk of
    every column first (+35 MB for 30 cards of a 426k library); slices copy nothing."""
    rows = np.asarray(rows, dtype=np.int64)
    t = t.select(_CARD_KEYS)
    if not len(rows):
        return t.slice(0, 0).to_pandas()
    cuts = np.flatnonzero(np.diff(rows) != 1) + 1          # runs of consecutive rows
    return pa.concat_tables([t.slice(int(r[0]), len(r)) for r in np.split(rows, cuts)]).to_pandas()


TIERS, SHOWS, SORTS = ("all", "ultra", "rare", "uncommon", "common"), ("all", "unlocked", "locked"), ("rare", "common", "recent")


def query_cards(snap: Path, *, tier: str = "all", show: str = "all", q: str = "",
                app: int | None = None, sort: str = "rare", offset: int = 0, limit: int = 30) -> dict:
    """One page of cards, filtered/sorted exactly like TrophyCase's client-side
    `filtered` (stable sorts over library order, so ties match the old UI): the
    precomputed order of `sort`, kept where the filters match. A few MB per request."""
    t = _cards_table(snap)
    conds = []
    if tier != "all":
        conds.append(pc.equal(t["tier"], tier))
    if show != "all":
        conds.append(t["achieved"] if show == "unlocked" else pc.invert(t["achieved"]))
    if app is not None:
        conds.append(pc.equal(t["appid"], app))
    if q.strip():
        ql = q.strip().lower()
        conds.append(pc.fill_null(pc.or_(pc.match_substring(t["ln"], ql),
                                         pc.match_substring(t["lg"], ql)), False))
    order = t[f"o_{sort}"].to_numpy()
    if conds:
        mask = conds[0]
        for c in conds[1:]:
            mask = pc.and_(mask, c)
        order = order[mask.to_numpy(zero_copy_only=False)[order]]
    return {"cards": _card_dicts(_rows(t, order[offset:offset + limit])), "total": int(len(order))}


def game_detail(snap: Path, app: int) -> dict | None:
    """One game's summary + its achievements (library order) — the game view."""
    g = next((g for g in read_summary(snap)["games"] if g["app"] == app), None)
    if g is None:
        return None
    t = _cards_table(snap)
    rows = np.flatnonzero(pc.equal(t["appid"], app).to_numpy(zero_copy_only=False))
    return {**g, "achievements": _card_dicts(_rows(t, rows))}


if __name__ == "__main__" and sys.argv[1:2] == ["--mapped"]:
    write_mapped(Path(sys.argv[2]), sys.argv[3])
elif __name__ == "__main__" and sys.argv[1:2] == ["--summarize"]:
    write_library_files(Path(sys.argv[2]), sys.argv[3])
