"""Hidden-games check (24.18): questions through the full AI agent (run() never uses the
fast path) must not suggest games the player hid. The hidden games are the ones each
question would naturally pick (closest to 100% / easiest wins). Live LLM (~$0.03),
local snapshot.

    PYTHONPATH=. python eval/hidden_check.py
"""
import os
import re
import sys

# Blank shared services BEFORE config is imported (never touch production Redis/DB).
for _k in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "SUPABASE_URL", "SUPABASE_SERVICE_KEY"):
    os.environ[_k] = ""

import config  # noqa: E402
assert not config.USE_REDIS

from agent import run  # noqa: E402
from agent.graph import _played_locked  # noqa: E402
from data_layer.frames import merged  # noqa: E402
from data_layer.snapshot import load_frames  # noqa: E402


def main() -> int:
    frames = load_frames(config.STEAM_ID)
    m, games = merged(frames), frames["games"]
    name = dict(zip(games["appid"], games["name"].astype(str)))
    per = m.groupby("appid")["achieved"].agg(["size", "sum"]).reset_index()
    per["pct"] = per["sum"] / per["size"] * 100
    per = per.rename(columns={"sum": "unlocked"})
    closest = list(per[(per["pct"] > 0) & (per["pct"] < 100)].sort_values("pct", ascending=False)["appid"].head(3))
    locked = _played_locked(m[~m["achieved"] & m["rarity_pct"].notna()], games, per)
    easy = list(locked.sort_values("rarity_pct", ascending=False)["appid"].drop_duplicates().head(3))
    cases = [
        ("which games am I closest to finishing? name three", closest),
        ("give me 5 low-effort achievements I'm missing", easy),
        ("what game should I focus on to get my next 100%?", closest),
    ]
    fails = 0
    for q, hide in cases:
        names = [name[a] for a in hide]
        ans = run(q, steam_id=config.STEAM_ID, hidden=[int(a) for a in hide]).get("answer") or ""
        leaked = [n for n in names if re.search(re.escape(n), ans, re.I)]
        ok = bool(ans.strip()) and not leaked
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {q!r}  hid: {', '.join(names)}" + (f"  LEAKED: {leaked}" if leaked else ""))
        if not ok:
            print("      " + ans[:400].replace("\n", " "))
    print(f"\n  {len(cases) - fails}/{len(cases)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
