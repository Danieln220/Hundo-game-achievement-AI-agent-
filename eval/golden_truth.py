"""Correct answers for the golden questions, computed from the snapshot being tested
(24.12). Stored answers drifted every time the author unlocked something and the
local snapshot was rebuilt (691 → 719 …), failing a correct agent.

Each function returns the acceptable answers as a list: a question passes when ANY of
them appears in the agent's answer (same rule as before). None = the question doesn't
apply to this library (e.g. it doesn't own Rocket League) → reported as skipped.
"""
import pandas as pd

from data_layer.frames import merged


def _ctx(frames: dict) -> dict:
    m = merged(frames)
    games = frames["games"]
    per = m.groupby("appid")["achieved"].agg(unl="sum", tot="count")
    per["pct"] = per["unl"] / per["tot"] * 100
    return {"m": m, "games": games, "per": per, "name": dict(zip(games["appid"], games["name"]))}


def _names(c, appids) -> list[str]:
    return [str(c["name"].get(a, a)) for a in appids]


def _ties(s: pd.Series, best) -> list:
    """Index labels of every row equal to the best value (ties all count)."""
    return list(s[s == best].index)


def _pct(p: float) -> list[str]:
    return list(dict.fromkeys([f"{round(p, 2):g}", f"{p:.2f}", f"{p:.1f}"]))


def _game(c, title):
    hit = c["games"][c["games"]["name"] == title]
    return None if hit.empty else int(hit["appid"].iloc[0])


def _unlocked(c):
    return c["m"][c["m"]["achieved"]]


def _rarest(c) -> list[str]:
    u = _unlocked(c).dropna(subset=["rarity_pct"])
    return list(u[u["rarity_pct"] == u["rarity_pct"].min()]["display_name"])


def _easiest_locked(c, appid) -> list[str]:
    lk = c["m"][(c["m"]["appid"] == appid) & ~c["m"]["achieved"]].dropna(subset=["rarity_pct"])
    return list(lk[lk["rarity_pct"] == lk["rarity_pct"].max()]["display_name"])


def _in_game(title, fn):
    def wrap(c):
        a = _game(c, title)
        return None if a is None else fn(c, a)
    return wrap


def _latest(c) -> list[str]:
    u = _unlocked(c)
    r = u[u["unlock_time"] > 0].sort_values("unlock_time").iloc[-1]
    return [str(r["display_name"]), c["name"].get(r["appid"], "")]


def _closest(c) -> list[str]:
    p = c["per"][c["per"]["unl"] < c["per"]["tot"]]["pct"]
    return _names(c, _ties(p, p.max()))


def _fewest_left(c) -> list[str]:
    p = c["per"][(c["per"]["unl"] > 0) & (c["per"]["unl"] < c["per"]["tot"])]
    left = p["tot"] - p["unl"]
    return _names(c, _ties(left, left.min()))


TRUTH = {
    "q01": lambda c: [str(int(c["m"]["achieved"].sum()))],
    "q02": _closest,
    "q03": lambda c: _names(c, c["per"][c["per"]["unl"] == c["per"]["tot"]].index) or ["none", "haven't", "no games"],
    "q04": _rarest,
    "q05": lambda c: (lambda u: list(u[u["rarity_pct"] == u["rarity_pct"].max()]["display_name"]))(
        _unlocked(c).dropna(subset=["rarity_pct"])),
    "q06": lambda c: _names(c, [c["games"].loc[c["games"]["playtime"].idxmax(), "appid"]]),
    "q07": lambda c: _names(c, c["games"][~c["games"]["appid"].isin(c["per"].index)]["appid"]),
    "q08": lambda c: [str(int(c["m"]["hidden"].sum()))],
    "q09": lambda c: [str(int((c["m"]["hidden"] & c["m"]["achieved"]).sum()))],
    "q10": lambda c: _names(c, _ties(c["per"]["tot"], c["per"]["tot"].max())),
    "q11": _in_game("Left 4 Dead 2", lambda c, a: _pct(c["per"].loc[a, "pct"])),
    "q12": lambda c: [str(int((c["per"]["unl"] > 0).sum()))],
    "q13": lambda c: _pct(c["per"]["pct"].mean()),
    "q14": lambda c: _names(c, _ties(c["per"]["unl"], c["per"]["unl"].max())),
    "q15": _latest,
    "q16": lambda c: [str(int((_unlocked(c)["rarity_pct"] < 5).sum()))],
    "q17": _in_game("Rocket League", lambda c, a: _pct(c["per"].loc[a, "pct"])),
    "q18": lambda c: (lambda p: _names(c, _ties(p, p.min())))(c["per"][c["per"]["unl"] > 0]["pct"]),
    "q19": _in_game("Assetto Corsa", lambda c, a: [str(int(c["per"].loc[a, "tot"]))]),
    "q20": _rarest,
    "q21": _in_game("Rocket League", _easiest_locked),
    "q22": _fewest_left,
    "q23": _in_game("Rocket League", lambda c, a: _easiest_locked(c, a)
                    + [f"{int(c['per'].loc[a, 'unl'])}/{int(c['per'].loc[a, 'tot'])}"]),
    "q24": lambda c: [str(int(c["m"]["achieved"].sum()))] + _rarest(c),
}


def expected_for(frames: dict) -> dict[str, list[str] | None]:
    """{question id: acceptable answers, or None when it doesn't apply}."""
    c = _ctx(frames)
    return {qid: fn(c) for qid, fn in TRUTH.items()}
