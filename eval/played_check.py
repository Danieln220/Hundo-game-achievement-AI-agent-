"""Played-games check (24.17): typed "easy wins" questions go through the full AI agent
(run() never uses the fast-path), and the answer must not suggest games the player
hasn't played (no unlock and < 2 h). Live LLM (~$0.05), local snapshot.

    PYTHONPATH=. python eval/played_check.py
"""
import os
import sys

# Blank shared services BEFORE config is imported (never touch production Redis/DB).
for _k in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "SUPABASE_URL", "SUPABASE_SERVICE_KEY"):
    os.environ[_k] = ""

import config  # noqa: E402
assert not config.USE_REDIS

from agent import run  # noqa: E402
from agent.graph import PLAYED_MIN_MINUTES  # noqa: E402
from data_layer.frames import merged  # noqa: E402
from data_layer.snapshot import load_frames  # noqa: E402

CASES = [
    "which achievements would be the quickest for me to pick up?",
    "give me 5 low-effort achievements I'm missing",
    "list the most common achievements I still don't have",
    "what are some achievements most people have that I don't?",
]


def main() -> int:
    frames = load_frames(config.STEAM_ID)
    m, games = merged(frames), frames["games"]
    played = set(m.loc[m["achieved"], "appid"]) | set(games.loc[games["playtime"] >= PLAYED_MIN_MINUTES, "appid"])
    locked = m[~m["achieved"]].dropna(subset=["rarity_pct"]).sort_values("rarity_pct", ascending=False)
    # Unplayed games that WOULD show up among the easiest without the rule.
    bait = [str(n) for n in games.set_index("appid").loc[
        [a for a in locked["appid"].head(15).unique() if a not in played], "name"]]
    assert bait, "this library has no unplayed game among the easiest — check can't tell"
    print("unplayed games among the 15 easiest:", ", ".join(bait))
    fails = 0
    for q in CASES:
        ans = run(q, config.STEAM_ID).get("answer") or ""
        hit = [b for b in bait if b.lower() in ans.lower()]
        fails += bool(hit) or not ans
        print(f"{'FAIL' if hit or not ans else 'PASS'}  {q}" + (f"  [mentions {hit}]" if hit else ""))
    print(f"\n{len(CASES) - fails}/{len(CASES)} kept to played games")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
