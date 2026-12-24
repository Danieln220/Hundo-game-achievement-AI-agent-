"""24.5 funnel: what happened in the last N hours, from query_log + the DeepSeek balance.

  PYTHONPATH=. python eval/funnel.py [--hours 24] [--post]   # --post → FUNNEL_WEBHOOK_URL (Discord)
  python eval/funnel.py --selftest                            # the counting, on fake rows (no network)

On the VPS a daily cron (/etc/cron.d/hundo-funnel, 02:00 UTC) runs it with --post.
Visits/referrers are NOT here: Vercel → Analytics (the Hobby plan has no API for them).
"""
import argparse
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # config.py, without PYTHONPATH

LOW_BALANCE_USD = 3.0


def summarize(rows: list[dict], me: str, price: tuple, budget: float) -> dict:
    """Pure counting. `me` = the author's SteamID (their own testing is reported apart)."""
    c, askers, per_day = Counter(), set(), Counter()
    miss, hit, out = price
    for r in rows:
        route, sid = r.get("route") or "", r.get("steam_id")
        if route.startswith("session:"):
            c[route.split(":", 1)[1]] += 1
            continue
        cached = r.get("cache_hit_tokens") or 0
        usd = (max((r.get("prompt_tokens") or 0) - cached, 0) * miss + cached * hit
               + (r.get("completion_tokens") or 0) * out) / 1e6
        per_day[(r.get("created_at") or "")[:10]] += usd    # real money, whoever asked
        if sid == me:
            c["mine"] += 1
            continue
        c["questions"] += 1
        if sid == "demo":
            c["demo_q"] += 1
        elif sid:
            askers.add(sid)
        if not r.get("llm_calls"):
            c["free"] += 1
    return {"c": c, "people": len(askers), "spend": sum(per_day.values()),
            "cap_days": sorted(d for d, v in per_day.items() if budget > 0 and v >= budget)}


def render(s: dict, hours: int, budget: float, balance: float | None,
           fb: tuple[int, int] | None = None) -> str:
    c = s["c"]
    lines = [
        f"📊 **Hundo · last {hours} h**",
        f"Profiles: {c['demo']} demo opens · {c['building']} new · {c['ready']} returning · "
        f"{c['private']} private · {c['not_found']} not found",
        f"Questions: {c['questions']} ({c['demo_q']} demo · {c['questions'] - c['demo_q']} own, "
        f"{s['people']} people) · {c['free']} instant/cached · {c['questions'] - c['free']} AI",
        f"AI spend: ${s['spend']:.2f} (cap ${budget:.2f}/day) · DeepSeek balance "
        + (f"${balance:.2f}" if balance is not None else "unavailable"),
        f"You: {c['mine']} questions (not counted above) · Visits: Vercel → Analytics",
    ]
    if fb is not None:   # (new in the window, waitlist emails all time) — 19.1 trigger ≈ 25 emails
        lines.insert(3, f"Feedback: {fb[0]} new · waitlist emails: {fb[1]} total")
    if balance is not None and balance < LOW_BALANCE_USD:
        lines.append(f"⚠️ DeepSeek balance is low (${balance:.2f}) — top up at platform.deepseek.com, "
                     "or every AI question fails at $0.")
    for d in s["cap_days"]:
        lines.append(f"⚠️ The daily AI cap was reached on {d} — consider raising LLM_DAILY_BUDGET_USD.")
    return "\n".join(lines)


def _rows(since_iso: str) -> list[dict]:
    import requests
    from config import SUPABASE_URL, SUPABASE_SERVICE_KEY
    h = {"apikey": SUPABASE_SERVICE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}"}
    out, page = [], 1000      # PostgREST caps a response at 1000 rows → page through
    while True:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/query_log", headers=h, timeout=20, params={
            "select": "steam_id,route,llm_calls,prompt_tokens,completion_tokens,cache_hit_tokens,created_at",
            "created_at": f"gte.{since_iso}", "order": "created_at.asc",
            "limit": str(page), "offset": str(len(out))})
        r.raise_for_status()
        batch = r.json()
        out += batch
        if len(batch) < page:
            return out


def _feedback(since_iso: str) -> tuple[int, int] | None:
    """(submissions since, emails all time). None if the table isn't there yet."""
    import requests
    from config import SUPABASE_URL, SUPABASE_SERVICE_KEY
    try:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/feedback", timeout=20, params={"select": "email,created_at"},
                         headers={"apikey": SUPABASE_SERVICE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}"})
        r.raise_for_status()
        rows = r.json()   # ponytail: fetches every row; fine below ~1000 (PostgREST's cap) — count server-side then
    except Exception:
        return None
    return (sum((x.get("created_at") or "") >= since_iso for x in rows), len({x["email"] for x in rows if x.get("email")}))


def _dead_reports(since_iso: str) -> str | None:
    """24.18 line: "servers shut down" reports. None if the table isn't there yet."""
    import requests
    from config import SUPABASE_URL, SUPABASE_SERVICE_KEY
    try:
        r = requests.get(f"{SUPABASE_URL}/rest/v1/dead_report", timeout=20, params={"select": "appid,created_at"},
                         headers={"apikey": SUPABASE_SERVICE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}"})
        r.raise_for_status()
        rows = r.json()   # ponytail: every row; fine below ~1000 — count server-side then
    except Exception:
        return None
    new = sum((x.get("created_at") or "") >= since_iso for x in rows)
    return f"Dead-game reports: {new} new · {len({x['appid'] for x in rows})} games reported in total"


def _balance() -> float | None:
    import requests
    from config import LLM_API_KEY
    try:
        r = requests.get("https://api.deepseek.com/user/balance", timeout=15,
                         headers={"Authorization": f"Bearer {LLM_API_KEY}"})
        infos = r.json().get("balance_infos") or []
        usd = [float(i["total_balance"]) for i in infos if i.get("currency") == "USD"]
        return usd[0] if usd else None
    except Exception:
        return None


def _selftest() -> None:
    rows = [
        {"route": "session:demo"}, {"route": "session:demo"}, {"route": "session:building", "steam_id": "a"},
        {"route": "session:private", "steam_id": "p"},
        {"route": "fastpath:rarest", "steam_id": "demo", "created_at": "2026-12-15T01:00:00"},
        {"route": "analysis", "steam_id": "a", "llm_calls": 3, "prompt_tokens": 1_000_000,
         "cache_hit_tokens": 0, "completion_tokens": 0, "created_at": "2026-12-15T02:00:00"},
        {"route": "analysis", "steam_id": "ME", "llm_calls": 1, "prompt_tokens": 0,
         "cache_hit_tokens": 0, "completion_tokens": 100_000, "created_at": "2026-12-15T03:00:00"},
    ]
    s = summarize(rows, "ME", (1.32, 0.044, 3.96), 1.5)
    c = s["c"]
    assert (c["demo"], c["building"], c["private"]) == (2, 1, 1), c
    assert (c["questions"], c["demo_q"], c["free"], c["mine"], s["people"]) == (2, 1, 1, 1, 1), (c, s)
    assert abs(s["spend"] - (1.32 + 0.396)) < 1e-9 and s["cap_days"] == ["2026-12-15"], s
    text = render(s, 24, 1.5, 2.0)
    assert "2 demo opens" in text and "low" in text and "cap was reached on 2026-12-15" in text, text
    assert "low" not in render(s, 24, 1.5, 9.0)
    assert "Feedback: 2 new · waitlist emails: 5 total" in render(s, 24, 1.5, 9.0, (2, 5))
    assert "Feedback" not in render(s, 24, 1.5, 9.0)
    print("selftest ok")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--post", action="store_true", help="send to FUNNEL_WEBHOOK_URL")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return _selftest()
    from config import STEAM_ID, LLM_DAILY_BUDGET_USD, LLM_PRICE_PER_M
    since = (datetime.now(timezone.utc) - timedelta(hours=a.hours)).strftime("%Y-%m-%dT%H:%M:%S")
    text = render(summarize(_rows(since), STEAM_ID, LLM_PRICE_PER_M, LLM_DAILY_BUDGET_USD),
                  a.hours, LLM_DAILY_BUDGET_USD, _balance(), _feedback(since))
    dead = _dead_reports(since)
    if dead:
        text += "\n" + dead
    print(text)
    if a.post:
        import requests
        url = os.environ.get("FUNNEL_WEBHOOK_URL", "")
        if not url:
            sys.exit("FUNNEL_WEBHOOK_URL is not set — nothing posted.")
        requests.post(url, json={"content": text[:1990]}, timeout=15).raise_for_status()


if __name__ == "__main__":
    main()
