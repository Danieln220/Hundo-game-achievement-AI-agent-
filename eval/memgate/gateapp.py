"""The real api.main app + two test-only routes, served as ONE process like prod:
/_gate/mem     container cgroup memory (current/anon + peaks since last reset), API RSS, OOM kills
/_gate/sandbox one sandbox run of a typical analysis over the user's full data
/_gate/fast    8 fast-path shapes · /_gate/audit  audit metrics + session header
TEST-ONLY — never deployed. Run: uvicorn gateapp:app (eval/memgate on PYTHONPATH, cwd /app)."""
import threading, time
from api.main import app
from agent.sandbox import run_user_code

CG = "/sys/fs/cgroup/"
peak = {"cur": 0, "anon": 0}

def _cg():
    st = dict(l.split() for l in open(CG + "memory.stat"))
    return int(open(CG + "memory.current").read()), int(st["anon"])

def _sampler():
    while True:
        c, a = _cg()
        peak["cur"], peak["anon"] = max(peak["cur"], c), max(peak["anon"], a)
        time.sleep(0.02)

threading.Thread(target=_sampler, daemon=True).start()
MB = 1 << 20

@app.get("/_gate/mem")
def mem(reset: bool = False):
    c, a = _cg()
    rss = next(int(l.split()[1]) for l in open("/proc/self/status") if l.startswith("VmRSS")) // 1024
    ev = dict(l.split() for l in open(CG + "memory.events"))
    out = {"cur": c // MB, "anon": a // MB, "peak_cur": peak["cur"] // MB, "peak_anon": peak["anon"] // MB,
           "api_rss": rss, "oom_kill": int(ev.get("oom_kill", 0))}
    if reset:
        peak.update(cur=c, anon=a)
    return out

CODE = """
ach, pu, games = achievements, player_unlocks, games
m = ach.merge(pu, on=['appid', 'api_name'], how='left')
m['achieved'] = m['achieved'].fillna(False)
g = m.groupby('appid').agg(total=('api_name', 'size'), got=('achieved', 'sum'), avg=('rarity_pct', 'mean'))
g = g.join(games.set_index('appid')['name'])
g['pct'] = g['got'] / g['total'] * 100
result = g[g['pct'] < 100].sort_values('pct', ascending=False).head(10).to_string()
"""

CODE_DESC = CODE + """
hits = ach[ach['description'].str.contains('kill|defeat|collect', case=False, na=False)]
result = result + str(len(hits))
"""

@app.post("/_gate/sandbox")
def sandbox(sid: str, kind: str = "join"):
    t = time.time()
    r, e = run_user_code(CODE_DESC if kind == "desc" else CODE, steam_id=sid)
    return {"ok": r is not None, "error": e, "s": round(time.time() - t, 2)}

FAST_QS = ["what's my rarest achievement?", "my 5 rarest achievements", "last 5 achievements I unlocked",
           "easiest achievements I'm missing", "how many hidden achievements do I have?",
           "which games am I closest to 100%?", "what's my overall completion?", "games with no achievements"]

@app.post("/_gate/fast")
def fast(sid: str):
    from agent.fastpath import fast_answer
    t = time.time()
    routes = [(fast_answer(q, sid) or {}).get("route") for q in FAST_QS]
    return {"routes": routes, "s": round(time.time() - t, 2)}

@app.post("/_gate/audit")
def audit(sid: str):
    from agent.graph import _audit_metrics
    from data_layer.snapshot import load_frames
    from data_layer.library import header_stats
    t = time.time()
    f = load_frames(sid)
    a = _audit_metrics(f)
    return {"total": a["total_achievements"], "header": header_stats(f), "s": round(time.time() - t, 2)}
