"""library._curator as of 24.7b (row filters) — the reference eval/library_check.py
compares the by-index version against. Not imported by the app."""
def _curator(merged: pd.DataFrame, games_out: list[dict], gname: dict) -> dict:
    def tag(df):
        return [
            {"name": r.display_name or r.api_name, "game": gname.get(r.appid, str(r.appid)),
             "pct": _pct(r.rarity_pct)}
            for r in df.itertuples(index=False)
        ]

    have_pct = merged[merged["rarity_pct"].notna()]
    # Rarest unlocked = lowest global %.
    rarest = tag(have_pct[have_pct["achieved"]].nsmallest(_RAREST_N, "rarity_pct"))
    # Quick wins = locked achievements most players already have.
    quick = tag(have_pct[~have_pct["achieved"]].nlargest(_QUICK_N, "rarity_pct"))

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


