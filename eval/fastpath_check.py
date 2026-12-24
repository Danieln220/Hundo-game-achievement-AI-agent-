"""Deterministic fast-path check (Step 19.3) — NO LLM calls, runs in seconds.

Asserts, against the local snapshot:
  1. HITS  — each shape fires on several phrasings and its numbers match the
             frames (expected values are computed here, independently).
  2. MISSES — compound / follow-up / guide / unowned-scope questions must
             return None (they belong to the full agent).
  3. SPEED — a fast-path answer completes in well under a second of compute.

Usage (from repo root):  python -m eval.fastpath_check
"""
import re
import sys
import time

from agent.fastpath import fast_answer
from config import STEAM_ID
from data_layer.snapshot import load_frames

ok_count = fail_count = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global ok_count, fail_count
    status = "PASS" if cond else "FAIL"
    ok_count += int(cond)
    fail_count += int(not cond)
    print(f"{status}  {label}" + (f"  [{detail}]" if detail and not cond else ""))


def main() -> None:
    frames = load_frames(STEAM_ID)
    games, ach, pu = frames["games"], frames["achievements"], frames["player_unlocks"]
    m = ach.merge(pu[["appid", "api_name", "achieved", "unlock_time"]],
                  on=["appid", "api_name"], how="left")
    m["achieved"] = m["achieved"].fillna(False).astype(bool)
    gname = dict(zip(games["appid"], games["name"].astype(str)))

    # Independent expected values.
    total_unlocked = int(m["achieved"].sum())
    have = m[m["achieved"] & m["rarity_pct"].notna()]
    rarest_name = str(have.loc[have["rarity_pct"].idxmin()]["display_name"])
    most_played = str(games.loc[games["playtime"].idxmax()]["name"])
    per = m.groupby("appid").agg(total=("achieved", "size"),
                                 unlocked=("achieved", "sum")).reset_index()
    per["pct"] = per["unlocked"] / per["total"] * 100
    perfect = [gname[a] for a in per[(per["unlocked"] >= per["total"])]["appid"]]
    started = per[(per["unlocked"] > 0) & (per["pct"] < 100)].copy()
    started["remaining"] = started["total"] - started["unlocked"]
    focus_game = gname[started.sort_values("remaining").iloc[0]["appid"]]
    focus_left = int(started.sort_values("remaining").iloc[0]["remaining"])
    closest_game = gname[started.sort_values("pct", ascending=False).iloc[0]["appid"]]
    hidden_total = int(m["hidden"].sum())
    u = m[m["achieved"] & (m["unlock_time"] > 0)]
    last_unlock = str(u.loc[u["unlock_time"].idxmax()]["display_name"])
    recent_games = [gname[a] for a in
                    u.sort_values("unlock_time", ascending=False)["appid"]
                    .drop_duplicates().head(3)]

    def hits(question: str, shape: str, *must_contain: str) -> None:
        r = fast_answer(question)
        got = (r or {}).get("route", "None")
        ans = (r or {}).get("answer", "")
        good = r is not None and got == f"fastpath:{shape}" and all(
            s.lower() in ans.lower() for s in must_contain)
        check(f"HIT  {question!r} -> {shape}", good, f"got route={got} answer={ans[:90]}")

    def misses(question: str) -> None:
        r = fast_answer(question)
        check(f"MISS {question!r} -> agent", r is None,
              f"got {r and r.get('route')}: {(r or {}).get('answer', '')[:80]}")

    # ── hits ──────────────────────────────────────────────────────────────────
    hits("What's my rarest achievement?", "rarest", rarest_name)
    hits("rarest achievement I have unlocked", "rarest", rarest_name)
    hits("top 3 rarest achievements", "rarest", rarest_name)
    hits("How many achievements have I unlocked?", "totals", str(total_unlocked))
    hits("what is my overall completion?", "totals", str(total_unlocked))
    hits("Which game have I played the most?", "most_played", most_played)
    hits("which games have I fully completed?", "perfect", *(perfect[:1] or ["closest"]))
    hits("what games am I closest to finishing at 100%?", "closest", closest_game)
    hits("what should I play next?", "next_target", focus_game, str(focus_left))
    hits("easiest achievements I haven't unlocked", "easy_wins")
    hits("easy wins in Rocket League", "easy_wins", "Rocket League")
    hits("what is my completion percentage in Rocket League?", "game_pct", "Rocket League")
    hits("What percentage of Left 4 Dead 2 achievements have I unlocked?", "game_pct",
         "Left 4 Dead 2")
    hits("how many achievements are left in Company of Heroes 3?", "game_remaining",
         "Company of Heroes 3", "6")
    hits("how many hidden achievements are there in my games?", "hidden", str(hidden_total))
    hits("what was my latest unlock, which achievement?", "recent", last_unlock)
    hits("Which three of my games have the most recent achievement unlock?", "recent",
         *recent_games)
    hits("what were my last 5 unlocks?", "recent", last_unlock)
    # 24.11: "recently" (no number) went to the agent (~28s) and answered "nothing in the
    # last 30 days" — it should list the last few unlocks instantly.
    hits("What did I unlock recently?", "recent", last_unlock, "5 most recent")
    hits("show me my recent achievements", "recent", last_unlock, "5 most recent")
    hits("three rarest achievements", "rarest", rarest_name)
    hits("which game has the most achievements?", "game_most_ach")
    hits("my stalled games?", "stalled")
    # 24.11: "abandon" (verb) went to the agent: 24-48s and a different definition each run.
    hits("Which games did I abandon?", "stalled")
    hits("which of my games have no achievements?", "no_ach_games")

    # 24.11: a trivia game has several achievements with the SAME name — easy wins listed
    # "Super Trivia Champion" four times. A name+game pair appears once.
    import re as _re
    _ew = (fast_answer("easy wins") or {}).get("answer", "")
    _pairs = _re.findall(r"- \*\*(.+?)\*\* \(.*?\) — (.+)", _ew)
    check("easy wins never repeat the same achievement name in the same game",
          bool(_pairs) and len(_pairs) == len(set(_pairs)), _pairs)

    # 24.11: "only 0% of players have it" (0.04%) and "100% · 9 to go" (4991/5000).
    from agent.graph import _pct, _pct_left
    check("tiny rarities read '<0.1%', never '0%'",
          [_pct(0.0), _pct(0.04), _pct(0.4), _pct(78.57)] == ["<0.1%", "<0.1%", "0.4%", "78.6%"])
    check("percent never reads 100% while achievements remain",
          [_pct_left(99.82, 9), _pct_left(100, 0), _pct_left(50.4, 3)] == ["99%", "100%", "50%"])

    # 24.12: "4991/5000 in 3h ≈ 1919.6/hr, roughly 0h left" — bulk/idle games have no pace.
    from agent.graph import _pace_line
    check("pace: under an hour reads 'under an hour', not '0h'",
          "**under an hour** left" in _pace_line(76, 77, 12) and "0h" not in _pace_line(76, 77, 12))
    check("pace: bulk/idle unlock rates (>60/hr) get no pace line", _pace_line(4991, 5000, 3) == "")
    check("pace: a normal pace still shows hours", "roughly **2h** left" in _pace_line(81, 83, 82))

    # ── must fall through to the agent ────────────────────────────────────────
    misses("Build me a roadmap to 100% Rocket League")
    misses("how long to 100% Hollow Knight?")
    misses("audit my profile")
    misses("give me a full report")
    misses("how do I unlock Friendly in Rocket League?")
    misses("what about Rocket League?")                    # follow-up
    misses("what games did I play recently?")             # playtime, not unlocks
    # 24.13 live misses: a different question answered instantly is worse than a slow right one
    misses("which game took me the longest from first unlock to last unlock?")
    misses("which of my games has the most hidden achievements?")
    misses("how many hidden achievements are in Hollow Knight?")
    hits("how many hidden achievements have I unlocked?", "hidden")
    misses("when did I unlock it?")                        # pronoun, needs history
    misses("compare me with my friends")
    misses("How many achievements does Assetto Corsa have and how many have I unlocked?")
    misses("what's my rarest achievement in Elden Ring?")  # unowned scope → agent
    misses("hi")
    misses("why do I keep abandoning RPGs?")
    # grouped / time-filtered — no shape answers these (live bug 2026-11-18)
    misses("How many achievements did I unlock per year? Just the numbers.")
    misses("how many achievements did I unlock in 2024?")
    misses("what's my rarest achievement in 2023?")
    misses("show my unlocks by month")
    misses("how many achievements have I unlocked this year?")
    misses("break down my total achievements")
    misses("chart my overall completion")

    # ── 24.17: easy wins only from PLAYED games (≥1 unlock or ≥2 h) ─────────────
    import pandas as pd
    from agent.fastpath import _build_ctx, _easy_wins
    from agent.graph import _audit_metrics

    def tiny(game_rows, ach_rows, unlocked):
        g = pd.DataFrame(game_rows, columns=["appid", "name", "playtime"]).astype({"appid": "int64", "playtime": "int64"})
        a = pd.DataFrame([(ap, n, n, "", r, False) for ap, n, r in ach_rows],
                         columns=["appid", "api_name", "display_name", "description", "rarity_pct", "hidden"])
        u = pd.DataFrame([(ap, n, n in unlocked, 1700000000 if n in unlocked else 0) for ap, n, _ in ach_rows],
                         columns=["appid", "api_name", "achieved", "unlock_time"])
        return {"games": g, "achievements": a, "player_unlocks": u}

    played = tiny([(1, "Played Game", 300), (2, "Untouched Game", 0), (3, "Idled Game", 60)],
                  [(1, "Got It", 10.0), (1, "Played Easy", 50.0), (2, "Launch Untouched", 99.0),
                   (3, "Launch Idled", 95.0)], {"Got It"})
    ans = _easy_wins("easiest achievements", _build_ctx(played)) or ""
    check("easy wins skip unplayed + <2 h games", "Played Easy" in ans and "Untouched" not in ans
          and "Idled" not in ans and "whole library" not in ans, ans)
    names = [w["name"] for w in _audit_metrics(played)["easy_wins"]]
    check("audit easy wins skip unplayed games", names == ["Played Easy"], str(names))
    fresh = tiny([(2, "Untouched Game", 0)], [(2, "Launch Untouched", 99.0)], set())
    ans = _easy_wins("easiest achievements", _build_ctx(fresh)) or ""
    check("nothing played -> whole library, and says so", "Launch Untouched" in ans and "whole library" in ans, ans)

    # ── 24.18: games the player HID are never picked; totals still count them ──
    from agent.fastpath import _closest, _next_target, _stalled, _totals
    lib = tiny([(1, "Dead Server", 500), (2, "Alive Game", 500)],
               [(1, "D1", 90.0), (1, "D2", 80.0), (1, "D3", 70.0), (2, "A1", 60.0), (2, "A2", 50.0),
                (2, "A3", 40.0), (2, "A4", 30.0), (2, "A5", 20.0), (2, "A6", 10.0), (2, "A7", 5.0),
                (2, "A8", 4.0), (2, "A9", 3.0), (2, "A10", 2.0), (2, "A11", 1.0)],
               {"D1", "D2", "A1"})           # Dead 67% (closest, fewest left); Alive 9% (stalled)
    open_ctx, hid_ctx = _build_ctx(lib), _build_ctx(lib, hidden=[1])
    for label, fn, q in [("closest", _closest, "closest to 100%"), ("next target", _next_target, "what should i play"),
                         ("easy wins", _easy_wins, "easiest achievements")]:
        before, after = fn(q, open_ctx) or "", fn(q, hid_ctx) or ""
        check(f"hidden: {label} drops the hidden game", "Dead Server" in before
              and "Dead Server" not in after and "D3" not in after and "Alive Game" in after, f"{before!r} -> {after!r}")
    st_open, st_hid = _stalled("stalled", open_ctx) or "", _stalled("stalled", _build_ctx(lib, hidden=[2])) or ""
    check("hidden: stalled drops the hidden game", "Alive Game" in st_open and "Alive Game" not in st_hid,
          f"{st_open!r} -> {st_hid!r}")
    check("hidden: totals still count hidden games",
          _totals("how many achievements have I unlocked", open_ctx) == _totals("how many achievements have I unlocked", hid_ctx))
    check("hidden: empty list changes nothing",
          _easy_wins("easiest achievements", _build_ctx(lib, hidden=[])) == _easy_wins("easiest achievements", open_ctx))
    aud_open, aud_hid = _audit_metrics(lib), _audit_metrics(lib, hidden=[1])
    check("hidden: audit picks skip it, totals don't",
          aud_open["focus"]["game"] == "Dead Server" and aud_hid["focus"]["game"] == "Alive Game"
          and all(w["game"] != "Dead Server" for w in aud_hid["easy_wins"])
          and aud_hid["total_unlocked"] == aud_open["total_unlocked"], str(aud_hid.get("focus")))

    # ── speed ────────────────────────────────────────────────────────────────
    t0 = time.perf_counter()
    fast_answer("What's my rarest achievement?")
    dt = time.perf_counter() - t0
    check(f"SPEED fast_answer in {dt * 1000:.0f}ms (< 1000ms)", dt < 1.0)

    print(f"\n  {ok_count} passed, {fail_count} failed")
    sys.exit(1 if fail_count else 0)


if __name__ == "__main__":
    main()
