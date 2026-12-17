"""Frame-contract checks (columns AND dtypes, empty or not) + the consumers that
broke on untyped empty frames (2026-09-15: HTTP 500 on zero-unlock profiles).
Offline, no network, no LLM.  Run:  py eval/frames_check.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

import os  # noqa: E402

from data_layer.frames import (  # noqa: E402
    frames_from_dir, GAMES_DTYPES, ACHIEVEMENTS_DTYPES, PLAYER_UNLOCKS_DTYPES,
    write_mapped, version_of, merged as merge_unlocks, _mapped,
)
from data_layer.library import header_stats  # noqa: E402

_results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    _results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"\n      {detail}" if detail and not ok else ""))


def dtypes_ok(frames) -> tuple[bool, str]:
    want = {"games": GAMES_DTYPES, "achievements": ACHIEVEMENTS_DTYPES, "player_unlocks": PLAYER_UNLOCKS_DTYPES}
    for name, exp in want.items():
        got = dict(frames[name].dtypes.astype(str))
        if list(got) != list(exp):
            return False, f"{name} columns {list(got)} != {list(exp)}"
        for col, dt in exp.items():
            g = got[col]
            # 'str' is pandas 3's string dtype; accept its spellings.
            if dt == "str" and g in ("str", "string", "object"):
                continue
            if g != dt:
                return False, f"{name}.{col} dtype {g} != {dt}"
    return True, ""


tmp = Path(tempfile.mkdtemp(prefix="hundo_frames_"))
try:
    # ── 1. completely empty directory (no snapshot at all) ───────────────────
    f = frames_from_dir(tmp / "missing")
    ok, why = dtypes_ok(f)
    check("empty dir: contract columns + dtypes", ok, why)
    pu = f["player_unlocks"]
    check("empty dir: boolean mask keeps columns (not a column selection)",
          list(pu[pu["achieved"]].columns) == list(PLAYER_UNLOCKS_DTYPES))
    check("empty dir: header_stats works", header_stats(f) == {"games": 0, "unlocked": 0, "total": 0, "perfect": 0},
          str(header_stats(f)))

    # ── 2. games but ZERO achievements/unlocks (the live 500 case) ───────────
    d = tmp / "no_ach"
    d.mkdir()
    (d / "owned_games.json").write_text(json.dumps({"response": {"game_count": 2, "games": [
        {"appid": 1, "name": "Game A", "playtime_forever": 30},
        {"appid": 2, "name": "Game B", "playtime_forever": 0},
    ]}}))
    for name in ("schemas.json", "achievements.json", "global_pct.json"):
        (d / name).write_text("{}")
    f = frames_from_dir(d)
    ok, why = dtypes_ok(f)
    check("no-achievement library: contract columns + dtypes", ok, why)
    check("no-achievement library: header_stats == 2 games / 0 / 0 / 0",
          header_stats(f) == {"games": 2, "unlocked": 0, "total": 0, "perfect": 0}, str(header_stats(f)))
    merged = f["achievements"].merge(f["player_unlocks"][["appid", "api_name", "achieved", "unlock_time"]],
                                     on=["appid", "api_name"], how="left")
    check("no-achievement library: library-style merge works", list(merged.columns)[:2] == ["appid", "api_name"])

    # ── 3. a normal tiny snapshot keeps its natural dtypes + values ──────────
    d2 = tmp / "tiny"
    d2.mkdir()
    (d2 / "owned_games.json").write_text(json.dumps({"response": {"games": [{"appid": 7, "name": "G", "playtime_forever": 120}]}}))
    (d2 / "schemas.json").write_text(json.dumps({"7": {"game": {"availableGameStats": {"achievements": [
        {"name": "A1", "displayName": "First", "description": "d", "hidden": 0},
        {"name": "A2", "displayName": "Second", "description": "", "hidden": 1},
    ]}}}}))
    (d2 / "achievements.json").write_text(json.dumps({"7": {"playerstats": {"achievements": [
        {"apiname": "A1", "achieved": 1, "unlocktime": 1700000000},
        {"apiname": "A2", "achieved": 0, "unlocktime": 0},
    ]}}}))
    (d2 / "global_pct.json").write_text(json.dumps({"7": {"achievementpercentages": {"achievements": [
        {"name": "A1", "percent": "61.5"}, {"name": "A2", "percent": 3.25},
    ]}}}))
    f = frames_from_dir(d2)
    ok, why = dtypes_ok(f)
    check("tiny snapshot: contract columns + dtypes", ok, why)
    ach = f["achievements"].set_index("api_name")
    check("tiny snapshot: rarity parsed from string AND number",
          abs(ach.loc["A1", "rarity_pct"] - 61.5) < 1e-9 and abs(ach.loc["A2", "rarity_pct"] - 3.25) < 1e-9)
    check("tiny snapshot: hidden is bool", bool(ach.loc["A2", "hidden"]) is True and bool(ach.loc["A1", "hidden"]) is False)
    check("tiny snapshot: header_stats", header_stats(f) == {"games": 1, "unlocked": 1, "total": 2, "perfect": 0}, str(header_stats(f)))

    # ---- 24.7a parquet format: same frames as the legacy JSON, and it wins ----
    legacy = f
    legacy["achievements"].assign(icon="x.jpg").to_parquet(d2 / "achievements.parquet", index=False)
    legacy["player_unlocks"].to_parquet(d2 / "unlocks.parquet", index=False)
    (d2 / "schemas.json").write_text("{}")   # if legacy JSON were read, rows would vanish
    pq = frames_from_dir(d2)
    ok, why = dtypes_ok(pq)
    check("parquet snapshot: contract dtypes", ok, why)
    check("parquet snapshot: same rows as legacy, icon column dropped",
          all(pq[k].reset_index(drop=True).equals(legacy[k].reset_index(drop=True)) for k in pq),
          str(list(pq["achievements"].columns)))

    d3 = tmp / "pq_empty"; d3.mkdir()
    (d3 / "owned_games.json").write_text(json.dumps({"response": {"games": []}}))
    empty = frames_from_dir(tmp / "missing")
    empty["achievements"].assign(icon=pd.Series(dtype="str")).to_parquet(d3 / "achievements.parquet", index=False)
    empty["player_unlocks"].to_parquet(d3 / "unlocks.parquet", index=False)
    pe = frames_from_dir(d3)
    ok, why = dtypes_ok(pe)
    check("empty parquet snapshot: typed, zero rows", ok and all(len(v) == 0 for v in pe.values()), why)
    check("empty parquet snapshot: header_stats works", header_stats(pe)["total"] == 0)

    # ---- 24.7b-2 mapped Arrow files: identical frames, version-checked ----
    def same(a, b):
        return all(a[k].reset_index(drop=True).equals(b[k].reset_index(drop=True))
                   and list(a[k].dtypes.astype(str)) == list(b[k].dtypes.astype(str)) for k in a)

    write_mapped(d2, version_of(d2))
    check("mapped (from parquet): files are used", _mapped(d2) is not None)
    mp = frames_from_dir(d2)
    check("mapped (from parquet): identical frames + dtypes", same(mp, pq))
    for f_ in ("achievements.parquet", "unlocks.parquet"):
        (d2 / f_).rename(d2 / (f_ + ".off"))
    check("mapped: read without the parquet files", same(frames_from_dir(d2), pq))
    for f_ in ("achievements.parquet", "unlocks.parquet"):
        (d2 / (f_ + ".off")).rename(d2 / f_)
    st = (d2 / "owned_games.json").stat()
    os.utime(d2 / "owned_games.json", (st.st_atime, st.st_mtime + 10))   # a rebuild landed
    check("mapped: stale version is ignored (falls back to parquet)", _mapped(d2) is None
          and same(frames_from_dir(d2), pq))
    write_mapped(d2, "123")                                              # tag != snapshot version
    check("mapped: wrong tag is ignored", _mapped(d2) is None)

    write_mapped(d3, version_of(d3))
    me = frames_from_dir(d3)
    ok, why = dtypes_ok(me)
    check("mapped empty snapshot: typed, zero rows", _mapped(d3) is not None and ok
          and all(len(v) == 0 for v in me.values()), why)

    # legacy JSON → mapped: identical to the JSON frames (real local snapshots too)
    real = Path("data/snapshot")
    sources = [p_ for p_ in sorted(real.glob("*/")) if (p_ / "owned_games.json").exists()] if real.exists() else []
    for i, src in enumerate(sources):
        dst = tmp / f"real{i}"
        shutil.copytree(src, dst)                                        # never write into data/snapshot
        want = frames_from_dir(dst)
        write_mapped(dst, version_of(dst))
        got = frames_from_dir(dst)
        check(f"mapped (legacy JSON, real #{i}, {len(want['achievements'])} achs): identical",
              _mapped(dst) is not None and same(got, want))
        plain = want["achievements"].merge(
            want["player_unlocks"][["appid", "api_name", "achieved", "unlock_time"]],
            on=["appid", "api_name"], how="left")
        plain["achieved"] = plain["achieved"].fillna(False).astype(bool)
        check(f"merged() == plain left join (real #{i})", merge_unlocks(got).equals(plain))

    # merged(): duplicate unlock rows repeat rows exactly like the plain join
    dup = {"achievements": pq["achievements"],
           "player_unlocks": pd.concat([pq["player_unlocks"], pq["player_unlocks"].head(1)], ignore_index=True)}
    plain = dup["achievements"].merge(dup["player_unlocks"], on=["appid", "api_name"], how="left")
    plain["achieved"] = plain["achieved"].fillna(False).astype(bool)
    check("merged(): duplicate unlock rows == plain join", merge_unlocks(dup).equals(plain) and len(plain) == 3)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# 24.12: two owned games with the SAME title (old + re-release: GTA III, Civ IV) — the AI
# picked one at random. The most-played keeps the plain title, the rest get "[appid]".
from data_layer.frames import _games_frame  # noqa: E402
gf = _games_frame([{"appid": 10, "name": "GTA III", "playtime_forever": 5},
                   {"appid": 20, "name": "GTA III", "playtime_forever": 900},
                   {"appid": 30, "name": "Hades", "playtime_forever": 1}])
check("duplicate titles: most-played keeps the name, others get [appid]",
      list(gf["name"]) == ["GTA III [10]", "GTA III", "Hades"], list(gf["name"]))
check("duplicate titles: names are unique afterwards", gf["name"].is_unique)

print()
passed, total = sum(_results), len(_results)
print(f"  {passed} passed, {total - passed} failed")
sys.exit(0 if passed == total else 1)
