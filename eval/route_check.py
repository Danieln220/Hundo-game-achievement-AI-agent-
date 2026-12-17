"""Route check (24.13): the planner's FIRST attempt runs without reasoning — does it
still send each question shape to the right route? Live LLM (~$0.02), local snapshot.

    PYTHONPATH=. python eval/route_check.py
"""
import os
import sys

# Blank shared services BEFORE config is imported (never touch production Redis/DB).
for _k in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "SUPABASE_URL", "SUPABASE_SERVICE_KEY"):
    os.environ[_k] = ""

import config  # noqa: E402
assert not config.USE_REDIS

from agent import graph as g  # noqa: E402
from data_layer.snapshot import load_frames  # noqa: E402

CASES = [
    ("which of my games have I been neglecting the longest?", "analysis"),
    ("compare my completion rate in short games vs long games", "analysis"),
    ("what's my longest unlock streak?", "analysis"),
    ("which day of the week do I unlock the most achievements?", "analysis"),
    ("how many achievements do I have left in games I've started?", "analysis"),
    ("plan to 100% Rocket League", "roadmap"),
    ("what should I grind to finish Forza Horizon 5? skip multiplayer", "roadmap"),
    ("path to my next 50 achievements", "roadmap"),
    ("give me a full report on my profile", "audit"),
    ("analyze my whole profile", "audit"),
    ("how long does it take to 100% Hollow Knight?", "timecost"),
    ("how many hours to finish Rocket League achievements?", "timecost"),
    ("how do I get the Finnish Ace achievement in War Thunder?", "howto"),
    ("any tips for unlocking Hatch Me If You Can in Forza Horizon 4?", "howto"),
    ("thanks, that's really helpful!", "chitchat"),
    ("who made you?", "chitchat"),
    ("what can you do?", "chitchat"),
]


def main() -> int:
    schema = g.inspect_schema_node({}, load_frames(config.STEAM_ID))["schema"]
    assert g.FAST_FIRST_ATTEMPT, "route check is for the no-reasoning first attempt"
    fails = 0
    for q, want in CASES:
        got = g.plan_code_node({"question": q, "schema": schema})["route"]
        ok = got == want
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {want:9} got {got:9} {q}")
    print(f"\n{len(CASES) - fails}/{len(CASES)} routed correctly")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
