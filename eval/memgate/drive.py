"""512 MB memory gate driver (24.7b-2) — see eval/memgate/README.md.
One row per step: container peak memory (total / anon), API RSS, OOM kills so far.
total includes droppable page cache (the mapped files) — ANON is the number that
gets a process killed. Usage: python eval/memgate/drive.py <steam_id> [<second_steam_id>]"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
import requests

B = "http://localhost:8000"
S1, S2 = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None
rows = []

def mem(reset=False):
    return requests.get(f"{B}/_gate/mem", params={"reset": reset}, timeout=30).json()

def step(name, fn):
    mem(reset=True)
    t = time.time()
    try:
        info = fn()
    except Exception as e:
        info = f"EXC {e!r}"[:200]
    m = mem()
    rows.append((name, m["peak_cur"], m["peak_anon"], m["api_rss"], m["oom_kill"], round(time.time() - t, 1), info))
    print(f"{name:<46} peak {m['peak_cur']:>4} (anon {m['peak_anon']:>4})  API rss {m['api_rss']:>4}  oom {m['oom_kill']}  {rows[-1][5]:>6}s  {str(info)[:150]}", flush=True)

def get(path, **p):
    r = requests.get(B + path, params=p, timeout=900)
    return r.status_code, r

def post(path, **p):
    return requests.post(B + path, params=p, timeout=900).json()

def cards(sid, **p):
    c, r = get("/library/cards", steam_id=sid, **p)
    return c if c != 200 else r.json()["total"]

QUERIES = [dict(), dict(sort="common"), dict(sort="recent"), dict(tier="ultra"), dict(show="locked"),
           dict(q="ab"), dict(q="zz q"), dict(offset=300_000, limit=120)]

step("rest (API idle)", lambda: "ok")
step("POST /session (summary child + mapped frames)",
     lambda: requests.post(f"{B}/session", json={"profile": S1}, timeout=900).json().get("status"))
step("GET /library", lambda: get("/library", steam_id=S1)[0])
step("8 card queries, concurrent", lambda: list(ThreadPoolExecutor(8).map(lambda q: cards(S1, **q), QUERIES)))
step("fast-path: 8 shapes", lambda: post("/_gate/fast", sid=S1))
step("audit metrics + header", lambda: post("/_gate/audit", sid=S1))
step("sandbox join", lambda: post("/_gate/sandbox", sid=S1))
step("sandbox join + description search", lambda: post("/_gate/sandbox", sid=S1, kind="desc"))

def collision(sid):
    with ThreadPoolExecutor(12) as ex:
        sb = ex.submit(post, "/_gate/sandbox", sid=sid, kind="desc")
        time.sleep(0.2)
        fa = ex.submit(post, "/_gate/fast", sid=sid)
        au = ex.submit(post, "/_gate/audit", sid=sid)
        cs = [ex.submit(cards, sid, **q) for q in QUERIES]
        return {"sandbox": sb.result(), "fast": fa.result()["routes"].count(None), "audit": au.result()["total"],
                "cards": [c.result() for c in cs][:3]}
step("COLLISION: sandbox(desc) + fast + audit + 8 cards", lambda: collision(S1))
step("COLLISION again", lambda: collision(S1))

if S2:
    step("POST /session hunter2 (2nd summary child)",
         lambda: requests.post(f"{B}/session", json={"profile": S2}, timeout=900).json().get("status"))
    def two():
        with ThreadPoolExecutor(12) as ex:
            a, b = ex.submit(post, "/_gate/sandbox", sid=S1, kind="desc"), ex.submit(post, "/_gate/sandbox", sid=S2, kind="desc")
            fs = [ex.submit(post, "/_gate/fast", sid=s) for s in (S1, S2)]
            cs = [ex.submit(cards, s, **q) for s in (S1, S2) for q in QUERIES[:3]]
            return {"sb1": a.result()["ok"], "sb2": b.result()["ok"], "fast": [f.result()["routes"].count(None) for f in fs],
                    "cards": [c.result() for c in cs]}
    step("2 hunters: 2 sandboxes + 2 fast + 6 cards", two)
time.sleep(3)
step("rest (after everything)", lambda: "ok")
print("\nworst anon:", max(r[2] for r in rows), "MB   oom kills:", rows[-1][4])
