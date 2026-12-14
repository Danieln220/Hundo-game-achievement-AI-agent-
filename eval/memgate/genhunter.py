"""Synthetic hunter snapshot AT the achievement ceiling, parquet layout, written the
way the build writes it. Text lengths 1.8x the real local snapshots (api_name 17,
display 17, desc 41 chars), every string unique (pyarrow dedupes repeats on read,
which would understate memory). Runs INSIDE the image (see README.md).
Usage: python genhunter.py <out_dir> [achievements]"""
import json, sys, time
from pathlib import Path
import numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
sys.path.insert(0, "/app")
from data_layer.frames import ACHIEVEMENTS_PARQUET, UNLOCKS_PARQUET, ACHIEVEMENTS_DTYPES, PLAYER_UNLOCKS_DTYPES

out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
TOTAL = int(sys.argv[2]) if len(sys.argv) > 2 else 350_000
rng = np.random.default_rng(7)
OWNED = 2339
WITH_ACH = max(1530, TOTAL // 229)          # real hunter: ~229 achievements per game
ALPH = np.array(list("abcdefghijklmnopqrstuvwxyz      ABCDEFGHIJ"))

def texts(n, mean):
    lens = np.clip(rng.normal(mean, mean / 3, n), 3, mean * 3).astype(int)
    pool = rng.choice(ALPH, size=int(lens.sum()))
    cuts = np.concatenate([[0], np.cumsum(lens)])
    s = "".join(pool)
    return [f"{i:x}{s[cuts[i]:cuts[i + 1]]}" for i in range(n)]

counts = rng.lognormal(4.9, 0.9, WITH_ACH)
counts = np.maximum(1, np.round(counts / counts.sum() * TOTAL)).astype(int)
counts[np.argmax(counts)] += TOTAL - counts.sum()
appids = rng.choice(np.arange(10, 3_000_000, 10), OWNED, replace=False)
gnames = texts(OWNED, 17.2 * 1.8)
games = [{"appid": int(a), "name": gnames[i], "playtime_forever": int(rng.integers(0, 20000)),
          "has_community_visible_stats": i < WITH_ACH} for i, a in enumerate(appids)]
ach_app = np.repeat(appids[:WITH_ACH], counts)
n = len(ach_app)
no_stats = set(rng.choice(appids[:WITH_ACH], WITH_ACH // 50, replace=False))
pct = np.round(rng.beta(0.6, 2.2, n) * 100, 1)
pct[np.isin(ach_app, list(no_stats))] = np.nan
api = texts(n, 16.8 * 1.8)
ach = pd.DataFrame({
    "appid": ach_app.astype("int64"), "api_name": api,
    "display_name": texts(n, 16.7 * 1.8), "description": texts(n, 41.0 * 1.8),
    "rarity_pct": pct, "hidden": rng.random(n) < 0.08,
}).astype(ACHIEVEMENTS_DTYPES)
ach["icon"] = [f"{a}/{h:040x}.jpg" for a, h in zip(ach_app, rng.integers(0, 2**62, n))]
got = rng.random(n) < 0.55
unl = pd.DataFrame({"appid": ach["appid"], "api_name": api, "achieved": got,
                    "unlock_time": np.where(got, rng.integers(1.3e9, 1.76e9, n), 0)}).astype(PLAYER_UNLOCKS_DTYPES)
pq.write_table(pa.Table.from_pandas(ach, preserve_index=False), out / ACHIEVEMENTS_PARQUET, row_group_size=25_000)
pq.write_table(pa.Table.from_pandas(unl, preserve_index=False), out / UNLOCKS_PARQUET, row_group_size=25_000)
(out / "meta.json").write_text(json.dumps({"built_at": int(time.time()), "games": OWNED, "failed": [],
                                           "ceiling_dropped_games": 300, "ceiling_dropped_achievements": 76_000}))
(out / "owned_games.json").write_text(json.dumps({"response": {"game_count": OWNED, "games": games}}))
print(f"{out}: {n} achievements, {WITH_ACH} games with achievements, {OWNED} owned")
