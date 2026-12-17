"""Questions DURING a big build (24.12) — the case 24.7a/24.7b never re-measured.
Hunter A is ready; hunter B builds from the fake Steam (sitecustomize.py). While B's
build runs, collisions on A (sandbox analysis + fast-path + audit + 8 card queries)
fire back to back. Pass = B ends "ready", every question answered, oom kills 0.
Usage: python eval/memgate/during_build.py <ready_sid> <new_sid>   (see README.md)"""
import sys, time
from concurrent.futures import ThreadPoolExecutor
import requests

B = "http://localhost:8000"     # helpers copied from drive.py (it runs its steps on import)
QUERIES = [dict(), dict(sort="common"), dict(sort="recent"), dict(tier="ultra"), dict(show="locked"),
           dict(q="ab"), dict(q="zz q"), dict(offset=300_000, limit=120)]

def mem(reset=False):
    return requests.get(f"{B}/_gate/mem", params={"reset": reset}, timeout=30).json()

def post(path, **p):
    return requests.post(B + path, params=p, timeout=900).json()

def cards(sid, **p):
    r = requests.get(f"{B}/library/cards", params={"steam_id": sid, **p}, timeout=900)
    return r.status_code if r.status_code != 200 else r.json()["total"]

def collision(sid):
    with ThreadPoolExecutor(12) as ex:
        sb = ex.submit(post, "/_gate/sandbox", sid=sid, kind="desc")
        time.sleep(0.2)
        fa = ex.submit(post, "/_gate/fast", sid=sid)
        au = ex.submit(post, "/_gate/audit", sid=sid)
        cs = [ex.submit(cards, sid, **q) for q in QUERIES]
        return {"sandbox": sb.result(), "fast": fa.result()["routes"].count(None), "audit": au.result()["total"],
                "cards": [c.result() for c in cs]}

A, NEW = sys.argv[1], sys.argv[2]
mem(reset=True)
requests.post(f"{B}/session", json={"profile": A}, timeout=900)
requests.get(f"{B}/library", params={"steam_id": A}, timeout=900)
base = mem()
print(f"A ready — anon {base['anon']} MB, API rss {base['api_rss']} MB", flush=True)

t0 = time.time()
print("start build B:", requests.post(f"{B}/session", json={"profile": NEW}, timeout=60).json().get("status"), flush=True)
rounds, bad, status = 0, [], "building"
while status == "building" and time.time() - t0 < 1200:
    try:
        r = collision(A)
        rounds += 1
        if not (r["sandbox"]["ok"] and r["fast"] == 0 and all(isinstance(c, int) for c in r["cards"])):
            bad.append(r)
    except Exception as e:
        bad.append(repr(e)[:200])
    s = requests.get(f"{B}/session/status", params={"steam_id": NEW}, timeout=60).json()
    status = s.get("status")
    m = mem()
    print(f"{time.time() - t0:6.0f}s  build {status:<9} {s.get('progress')}  peak anon {m['peak_anon']:>5} MB  "
          f"API rss {m['api_rss']:>4}  oom {m['oom_kill']}  rounds {rounds}  failed {len(bad)}", flush=True)

m = mem()
print(f"\nbuild B: {status} after {time.time() - t0:.0f}s · {rounds} question rounds during it, {len(bad)} failed · "
      f"worst anon {m['peak_anon']} MB · oom kills {m['oom_kill']}")
for b in bad[:5]:
    print("  failed:", str(b)[:300])
