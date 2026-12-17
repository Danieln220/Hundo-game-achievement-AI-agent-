"""24.7b equivalence: the paged library (library.json + cards.arrow, query_cards,
game_detail) must give the SAME numbers as build_library() + the UI's old
client-side filter (web/src/components/TrophyCase.tsx `filtered`).
Runs on COPIES of every local snapshot (legacy JSON as-is, plus a parquet
conversion of each) in a temp SNAPSHOT_DIR — data/snapshot is never written.
Run: PYTHONPATH=. python eval/library_check.py"""
import os, shutil, subprocess, sys, tempfile
from pathlib import Path

os.environ["UPSTASH_REDIS_REST_URL"] = ""
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
from data_layer import snapshot as S, library as L  # noqa: E402
from data_layer.frames import frames_from_dir, ACHIEVEMENTS_PARQUET, UNLOCKS_PARQUET  # noqa: E402

import agent.fastpath as FP  # noqa: E402
import agent.graph as G  # noqa: E402

# The curator as it was before 24.7b-2 (row filters), to compare the by-index one.
_ns = {"_pct": L._pct, "_RAREST_N": L._RAREST_N, "_QUICK_N": L._QUICK_N,
       "_STALLED_N": L._STALLED_N, "_BEATABLE_N": L._BEATABLE_N, "pd": pd}
exec((Path(__file__).with_name("_old_curator.py")).read_text(), _ns)
OLD_CURATOR = _ns["_curator"]

FAST_QS = ["what's my rarest achievement?", "my 5 rarest achievements", "what's my most common achievement?",
           "last 5 achievements I unlocked", "my most recent achievement",
           "which three games did I most recently unlock achievements in?",
           "how many hidden achievements are there?", "how many hidden achievements have I unlocked?",
           "easiest achievements to get", "which games am I closest to 100%?", "what should I play next?",
           "my perfect games", "most played game", "which game has the most achievements?",
           "which game have I unlocked the most achievements in?", "games with no achievements",
           "how many of my games have I made progress in?", "stalled games", "what's my overall completion?"]
GAME_QS = ["rarest achievement in {g}", "easy wins in {g}", "last 3 achievements in {g}",
           "how many achievements left in {g}", "{g} completion percentage"]

_results = []
def check(label, ok, detail=""):
    _results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"\n      {str(detail)[:400]}" if detail and not ok else ""))


def tier_of(pct):                       # web/src/tcTheme.ts tierOf
    if pct is None: return "common"
    return "ultra" if pct < 5 else "rare" if pct < 10 else "uncommon" if pct < 30 else "common"


def old_filter(cards, tier="all", show="all", q="", game=None, sort="rare"):
    """TrophyCase.tsx `filtered`, line for line (JS sort is stable, like sorted())."""
    q = q.strip().lower()
    out = [a for a in cards
           if (tier == "all" or tier_of(a["pct"]) == tier)
           and (show == "all" or (a["achieved"] if show == "unlocked" else not a["achieved"]))
           and (not q or q in a["name"].lower() or q in a["game"].lower())
           and (game is None or a["game"] == game)]
    if sort == "rare":
        return sorted(out, key=lambda a: 101 if a["pct"] is None else a["pct"])
    if sort == "common":
        return sorted(out, key=lambda a: -(-1 if a["pct"] is None else a["pct"]))
    return sorted(out, key=lambda a: -((a["t"] or 0) if a["achieved"] else -1))


def to_parquet(src: Path, dst: Path):
    """A parquet snapshot with the same content (icons in the short stored form)."""
    shutil.copytree(src, dst)
    fr = frames_from_dir(src)
    ach = fr["achievements"].copy()
    ic = L._icons_frame(src)
    ach = ach.merge(ic, on=["appid", "api_name"], how="left")
    ach["icon"] = ach["icon"].fillna("").map(S._short_icon)
    ach.to_parquet(dst / ACHIEVEMENTS_PARQUET, index=False)
    fr["player_unlocks"].to_parquet(dst / UNLOCKS_PARQUET, index=False)
    for f in ("schemas.json", "achievements.json", "global_pct.json"):
        (dst / f).unlink(missing_ok=True)


def compare(sid: str, label: str):
    lib = L.build_library(sid)
    snap = S.local_snapshot_dir(sid)
    version = S.snapshot_version(sid)
    S._FRAMES_CACHE.clear()
    # The real child path: python -m data_layer.library --summarize
    p = subprocess.run(L._summarize_cmd(snap, version), cwd=str(ROOT), capture_output=True, text=True)
    check(f"[{label}] summarize child exits 0", p.returncode == 0, p.stderr[-300:])
    if p.returncode:
        return
    s = L.read_summary(snap)
    check(f"[{label}] ensure_library sees the files as fresh (no rebuild)", L.ensure_library(sid) == snap.resolve())

    prof = dict(s["profile"]); ceiling = prof.pop("ceiling", "missing"); over = prof.pop("overCap", "missing")
    check(f"[{label}] profile", prof == lib["profile"] and ceiling is None, (prof, lib["profile"], ceiling))
    # 24.12: games past the build's game cap are counted so the page can say so
    check(f"[{label}] profile.overCap = the build's over_cap", over == int(S.snapshot_meta(sid).get("over_cap") or 0), over)
    old_games = [{k: v for k, v in g.items() if k != "achievements"} for g in lib["games"]]
    check(f"[{label}] games (totals, order)", s["games"] == old_games)
    cur = dict(s["curator"]); qc = cur.pop("quickCards")
    check(f"[{label}] curator", cur == lib["curator"], (cur, lib["curator"]))
    check(f"[{label}] curator.quickCards = the quick wins as full cards",
          [(c["name"], c["game"], c["pct"]) for c in qc] ==
          [(c["name"], c["game"], c["pct"]) for c in lib["curator"]["quick"]])
    for k in ("mix", "flex", "library"):
        check(f"[{label}] {k}", s[k] == lib[k], (s[k], lib[k]) if k != "flex" else "")
    tiers = {"all": len(lib["cards"]), **{t: sum(tier_of(c["pct"]) == t for c in lib["cards"])
                                          for t in ("ultra", "rare", "uncommon", "common")}}
    check(f"[{label}] tier counts", s["tiers"] == tiers, (s["tiers"], tiers))

    plan = L.next_plan(lib)
    nxt = s["next"]
    old_next = next((g for g in lib["games"] if plan and g["game"] == plan["game"]), None)
    check(f"[{label}] next-up game + its achievements = next_plan's pick",
          (nxt is None and plan is None) or (nxt == old_next), (nxt and nxt["game"], plan and plan["game"]))
    # /demo/plan feeds next_plan the summary instead of the whole library.
    check(f"[{label}] next_plan(summary) == next_plan(build_library)",
          L.next_plan({"games": [nxt] if nxt else [], "curator": s["curator"]}) == plan)

    # Paged cards vs the old client-side filter: every combination that matters.
    big = 10 ** 9
    combos = [dict(sort=so) for so in L.SORTS]
    combos += [dict(tier=t, sort="rare") for t in L.TIERS[1:]]
    combos += [dict(show=sh, sort=so) for sh in ("unlocked", "locked") for so in L.SORTS]
    if lib["games"]:
        g0, g1 = lib["games"][0], lib["games"][len(lib["games"]) // 2]
        word = (g1["game"].split() or ["x"])[0][:4]
        combos += [dict(q=word, sort="recent"), dict(q=word.upper() + "  ", sort="rare"),
                   dict(q="zzqqxx-no-match"), dict(app=g0["app"], sort="common"),
                   dict(app=g1["app"], show="locked", tier="common", q="a")]
    bad = []
    for c in combos:
        app = c.pop("app", None)
        game = next((g["game"] for g in lib["games"] if g["app"] == app), None) if app else None
        new = L.query_cards(snap, app=app, offset=0, limit=big, **c)
        old = old_filter(lib["cards"], game=game, **c)
        if new["cards"] != old or new["total"] != len(old):
            bad.append((c, app, new["total"], len(old)))
    check(f"[{label}] query_cards == old filter for {len(combos)} filter/sort combos", not bad, bad)

    full = L.query_cards(snap, sort="rare", offset=0, limit=big)["cards"]
    page = L.query_cards(snap, sort="rare", offset=30, limit=30)
    check(f"[{label}] paging: offset 30 / limit 30 is the right slice, total unchanged",
          page["cards"] == full[30:60] and page["total"] == len(full))

    bad = [g["app"] for g in lib["games"] if L.game_detail(snap, g["app"]) != g]
    check(f"[{label}] game_detail == build_library's game for all {len(lib['games'])} games", not bad, bad[:5])
    check(f"[{label}] game_detail of an unknown app → None", L.game_detail(snap, -1) is None)

    # 24.7b-2: the curator picks rows by index now — same picks as the old row filters.
    frames = frames_from_dir(snap)
    merged = frames["achievements"].merge(
        frames["player_unlocks"][["appid", "api_name", "achieved", "unlock_time"]],
        on=["appid", "api_name"], how="left")
    merged["achieved"] = merged["achieved"].fillna(False).astype(bool)
    gname = dict(zip(frames["games"]["appid"], frames["games"]["name"]))
    games_out = [{k: v for k, v in g.items() if k != "achievements"} for g in lib["games"]]
    check(f"[{label}] curator (by index) == the old row-filter curator",
          L._curator(merged, games_out, gname) == OLD_CURATOR(merged, games_out, gname))

    # The agent's fast-path + audit read the precomputed join (cards.arrow) now:
    # every answer must match the join they used to do themselves.
    check(f"[{label}] merged_view is available", L.merged_view(sid) is not None)
    names = [g["game"] for g in lib["games"][:3]]
    qs = FAST_QS + [q.format(g=g) for g in names for q in GAME_QS]
    real_mv = FP.merged_view
    try:
        new = [FP.fast_answer(q, sid) for q in qs]
        FP.merged_view = lambda _sid: None
        old = [FP.fast_answer(q, sid) for q in qs]
    finally:
        FP.merged_view = real_mv
    diff = [(q, a and a["answer"][:80], b and b["answer"][:80]) for q, a, b in zip(qs, new, old) if a != b]
    check(f"[{label}] fast-path: {len(qs)} questions, {sum(a is not None for a in new)} answered — "
          "same answers from the precomputed join", not diff, diff[:3])
    check(f"[{label}] audit metrics: precomputed join == own join",
          G._audit_metrics(frames, sid) == G._audit_metrics(frames))
    # 24.11: the window is anchored on the LAST unlock (keeps the eval deterministic), so it
    # must not be called "last 30 days" — the audit told a player idle since October that
    # they had "47 in the last 30 days" and the intro praised a "recent burst".
    _ew = [(e["name"], e["game"]) for e in G._audit_metrics(frames).get("easy_wins") or []]
    check(f"[{label}] audit easy wins never repeat a name+game pair", len(_ew) == len(set(_ew)), _ew)
    mom = G._audit_metrics(frames).get("momentum") or {}
    check(f"[{label}] audit momentum is labelled relative to the last unlock, not today",
          not mom or ("unlocks_30d_before_last" in mom and "unlocks_last_30d" not in mom), mom)


tmp = Path(tempfile.mkdtemp())
class NoStorage:                        # never hydrate from / talk to Supabase
    def using_supabase(self): return False
real_sd, real_storage = S.SNAPSHOT_DIR, S.storage
S.SNAPSHOT_DIR, S.storage = str(tmp), NoStorage()
try:
    src_root = ROOT / "data" / "snapshot"
    sids = sorted(d.name for d in src_root.iterdir() if (d / "owned_games.json").exists())
    check("at least one local snapshot to compare", sids, src_root)
    for sid in sids:
        shutil.copytree(src_root / sid, tmp / sid)
        compare(sid, f"json {sid[-4:]}")
        shutil.rmtree(tmp / sid)
        to_parquet(src_root / sid, tmp / sid)
        compare(sid, f"parquet {sid[-4:]}")
        shutil.rmtree(tmp / sid)
finally:
    S.SNAPSHOT_DIR, S.storage = real_sd, real_storage
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n  {sum(_results)} passed, {len(_results) - sum(_results)} failed")
sys.exit(0 if all(_results) else 1)
