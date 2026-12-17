"""TEST-ONLY fake Steam for the memory gate (24.12): lets a FULL big-library build run
in the prod image with no Steam calls, so a question can be asked at the build's peak.
Python imports sitecustomize at startup from PYTHONPATH, so with eval/memgate on it
(gate container only) the API and the build child both get it. The sandbox child runs
with -I and never sees it. Off unless HUNDO_FAKE_STEAM=1. Never deployed.

Shape = the real hunter (SaintYesser): 2,339 owned, 1,862 with achievements, ~229 per
game (capped at 2,000 fetched); texts 1.8x real length, every string unique."""
import os

if os.environ.get("HUNDO_FAKE_STEAM") == "1":
    import random, sys, time
    sys.path.insert(0, "/app")
    from data_layer import steam_client as sc

    OWNED, WITH_ACH, LATENCY = 2339, 1862, float(os.environ.get("FAKE_STEAM_LATENCY", "0.2"))
    _r0 = random.Random(7)
    POOL = "".join(_r0.choice("abcdefghijklmnopqrstuvwxyz      ABCDEFGHIJ") for _ in range(1 << 20))

    def _txt(r, tag, mean):      # slice of one random pool; the tag keeps every string unique
        n = max(3, int(r.gauss(mean, mean / 3)))
        o = r.randrange(len(POOL) - n)
        return tag + POOL[o:o + n]

    def _achs(appid):
        r = random.Random(appid)
        n = max(1, min(int(r.lognormvariate(4.9, 0.9) * 1.15), 5000))
        return r, [(f"{appid:x}{i:x}{_txt(r, '', 30)}", _txt(r, f"{i:x}", 31), _txt(r, f"{i:x}", 74),
                    round(r.betavariate(0.6, 2.2) * 100, 1)) for i in range(n)]

    def _slow():
        time.sleep(LATENCY * random.uniform(0.5, 1.5))

    def owned(steam_id):
        r = random.Random(int(steam_id))
        return {"response": {"game_count": OWNED, "games": [
            {"appid": 10 * (i + 1), "name": _txt(r, f"G{i} ", 31), "playtime_forever": r.randint(0, 20000),
             "has_community_visible_stats": i < WITH_ACH} for i in range(OWNED)]}}

    def schema(appid):
        _slow()
        _, a = _achs(appid)
        return {"game": {"availableGameStats": {"achievements": [
            {"name": n, "displayName": d, "description": s, "hidden": 0,
             "icon": f"{sc_icon}{appid}/{n[:8]}.jpg"} for n, d, s, _ in a]}}}

    def player(steam_id, appid):
        _slow()
        r, a = _achs(appid)
        return {"playerstats": {"achievements": [
            {"apiname": n, "achieved": int(r.random() < 0.4), "unlocktime": r.randint(1_300_000_000, 1_760_000_000)}
            for n, *_ in a]}}

    def pct(appid):
        _slow()
        _, a = _achs(appid)
        return {"achievementpercentages": {"achievements": [{"name": n, "percent": str(p)} for n, _, _, p in a]}}

    from data_layer.snapshot import _ICON_PREFIX as sc_icon  # noqa: E402
    sc.get_owned_games, sc.get_schema_for_game = owned, schema
    sc.get_player_achievements, sc.get_global_achievement_pct = player, pct
    sc.get_player_summary = lambda sid: {"steamid": sid, "personaname": "Gate hunter", "communityvisibilitystate": 3}
