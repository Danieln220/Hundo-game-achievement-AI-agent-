"""23.4a — _match_owned_game must need a WHOLE WORD, and a game CUE for
one-word titles. A miss is safe (the LLM title extractor picks it up); a false
positive silently answers about the wrong game.
Run: PYTHONPATH=. python eval/game_match_check.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
from agent.graph import _match_owned_game
from agent.fastpath import _scope
from agent.graph import _about_game

GAMES = pd.DataFrame({
    "appid": [1, 2, 3, 4, 5, 6, 7, 8, 9],
    "name": ["INSIDE", "Rust", "Control", "Prey", "ARK: Survival Evolved",
             "Hades", "Left 4 Dead 2", "Among Us", "Portal 2"],
})

# (question, expected owned title or None)
CASES = [
    # false positives the old bare-substring match produced
    ("am I inside the top 10 percent?", None),
    ("what's inside my library?", None),
    ("do I control my backlog?", None),
    ("prey on my easy wins", None),
    ("which games am I rustiest at?", None),
    ("is there an ark of achievements I'm missing?", None),
    ("my rarest achievement overall", None),
    ("what should I play next?", None),
    # real references still resolve
    ("build me a roadmap for INSIDE", "INSIDE"),
    ("how do I 100% Rust?", "Rust"),
    ("Rust achievements", "Rust"),
    ("tell me about Control", "Control"),
    ("easy wins in Prey", "Prey"),
    ("roadmap for Hades", "Hades"),
    ("easy wins in Left 4 Dead 2", "Left 4 Dead 2"),
    ("how many achievements in Among Us?", "Among Us"),
    ("closest to 100% in ARK: Survival Evolved", "ARK: Survival Evolved"),
    ("am I close to finishing Portal 2?", "Portal 2"),
    # a sequel we don't own must NOT resolve to the one we do
    ("roadmap for Hades II", None),
    ("roadmap for Portal 3", None),
]

_res = []
def check(label, ok, detail=""):
    _res.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"\n      {detail}" if detail and not ok else ""))

for q, want in CASES:
    hit = _match_owned_game(q, GAMES)
    got = hit[0] if hit else None
    check(f"{q[:44]:44} -> {got!r}", got == want, f"want {want!r}")

# the fast path inherits the same resolver — a library-wide question must stay
# library-wide, and a scoped one must keep its appid.
ctx = {"games": GAMES}
appid, _, ok = _scope("am I inside the top 10 percent?", ctx)
check("fastpath: 'inside' phrasing stays library-wide", appid is None and ok, f"{appid} {ok}")
appid, _, ok = _scope("rarest achievement in Prey", ctx)
check("fastpath: a real game reference still scopes", appid == 4 and ok, f"{appid} {ok}")

# 24.11: roadmap guide links must be about THIS game. The top search hit for Bomber
# Crew's "Skeleton Crew" was an Assassin's Creed page (same achievement name).
LINKS = [
    ({"title": "AC Black Flag Resynced: how to get Skeleton Crew", "url": "https://vandal.elespanol.com/en/assassin-s-creed-black-flag-resynced/skeleton-crew",
      "content": "Skeleton Crew achievement guide"}, "Bomber Crew", False),
    ({"title": "Skeleton Crew achievement in Bomber Crew", "url": "https://www.trueachievements.com/a1/skeleton-crew",
      "content": "Land with two crew"}, "Bomber Crew", True),
    ({"title": "Rainbow Six Siege: Jack of All Trades", "url": "https://x.com/r6", "content": ""},
     "Tom Clancy's Rainbow Six Siege", True),
    ({"title": "Hades guide: Escape", "url": "https://x.com/hades", "content": ""}, "Hades II", False),
    ({"title": "Hades II guide", "url": "https://x.com/hades-ii", "content": ""}, "Hades II", True),
    ({"title": "BioShock Infinite all achievements", "url": "https://x.com/b", "content": ""},
     "BioShock Infinite: Legacy Edition", True),
]
LINKS.append(({"title": "Grand Theft Auto III all achievements", "url": "https://x.com/gta3", "content": ""},
              "Grand Theft Auto III [12100]", True))    # the [appid] tag isn't a sequel number
for hit, game, want in LINKS:
    check(f"guide link about {game!r}: {hit['title'][:40]!r} -> {want}", _about_game(hit, game) == want)

# 24.12: duplicate titles carry " [appid]"; a roadmap for that copy must resolve to it,
# and a typed plain title to the plain (most-played) copy.
DUPS = pd.DataFrame({"appid": [12100, 12110], "name": ["Grand Theft Auto III [12100]", "Grand Theft Auto III"]})
check("tagged duplicate title resolves to its own copy",
      _match_owned_game("Build me a roadmap to 100% Grand Theft Auto III [12100]", DUPS) == ("Grand Theft Auto III [12100]", 12100))
check("plain title resolves to the plain copy",
      _match_owned_game("Build me a roadmap to 100% Grand Theft Auto III", DUPS) == ("Grand Theft Auto III", 12110))
from data_layer.frames import plain_title
check("web search never sees the [appid] tag", plain_title("Grand Theft Auto III [12100] how to unlock") == "Grand Theft Auto III how to unlock")

print()
p, t = sum(_res), len(_res)
print(f"  {p} passed, {t - p} failed")
sys.exit(0 if p == t else 1)
