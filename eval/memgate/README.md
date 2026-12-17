# 512 MB memory gate

Replays a big hunter against the **prod Docker image** at Render's limits (512 MB, no
swap) and prints the peak memory of each step: API at rest, `/session`, `/library`,
card queries, fast-path, audit, sandbox runs, and the worst collisions (sandbox +
fast-path + audit + 8 card queries at once; two hunters at once). No Steam calls, no
secrets, no LLM: synthetic snapshots, test-only routes.

Measure on Linux, never macOS (CLAUDE.md gotcha: pyarrow and glibc behave differently).

```bash
docker build -t hundo-api:gate .
G=$PWD/eval/memgate
# synthetic hunters (1.8x real text lengths, unique strings) in a scratch volume
docker run --rm -v $G:/gate:ro -v hundo-gate-snap:/app/data/snapshot hundo-api:gate sh -c "
  python /gate/genhunter.py /app/data/snapshot/76561190000000001 426000 &&
  cp -a /app/data/snapshot/76561190000000001 /app/data/snapshot/76561190000000002 &&
  python /gate/genhunter.py /app/data/snapshot/76561190000000007 500000"
docker run -d --name hundo-gate -m 512m --memory-swap 512m --cpus 1 -p 8000:8000 \
  -v $G:/gate:ro -v hundo-gate-snap:/app/data/snapshot -e PYTHONPATH=/gate \
  -e EXEC_TIMEOUT_SECONDS=30 -e RATE_LIMIT_READ_PER_MIN=1000 -e RATE_LIMIT_SESSION_PER_MIN=100 \
  hundo-api:gate sh -c "uvicorn gateapp:app --host 0.0.0.0 --port 8000"
python eval/memgate/drive.py 76561190000000001 76561190000000002
docker rm -f hundo-gate     # rerun from a fresh container for each measurement
```

Pass = every step succeeds and `oom kills: 0`. Read the **anon** column: "total" also
counts the memory-mapped files' page cache, which the kernel drops under pressure.
To re-measure the library children, delete `*.arrow` + `library.json` in the volume first.

Last runs (24.7b-2, 2026-12-14): 426k + 426k → worst anon 417–440 MB; 500k + 426k → 439 MB;
0 kills. Before mapped frames: the summary child alone was OOM-killed at 350k.

## Questions during a big build (24.12)

`sitecustomize.py` is a fake Steam (on only with `HUNDO_FAKE_STEAM=1`): the API and its build
child load it from PYTHONPATH, the sandbox child (`-I`) never does. Shape = the real hunter
(2,339 owned, 1,862 with achievements, ~417k achievements), 0.2 s per call. Limits = the VPS
(deploy/docker-compose.yml `mem_limit: 1536m`, 2 vCores).

```bash
docker run -d --name hundo-gate -m 1536m --memory-swap 1536m --cpus 2 -p 8000:8000 \
  -v $G:/gate:ro -v hundo-gate-snap:/app/data/snapshot -e PYTHONPATH=/gate -e HUNDO_FAKE_STEAM=1 \
  -e EXEC_TIMEOUT_SECONDS=30 -e RATE_LIMIT_READ_PER_MIN=5000 -e RATE_LIMIT_SESSION_PER_MIN=500 \
  -e RATE_LIMIT_STATUS_PER_MIN=5000 hundo-api:gate sh -c "uvicorn gateapp:app --host 0.0.0.0 --port 8000"
python eval/memgate/during_build.py 76561190000000001 76561190000000005   # a NEW id each run
```

Last runs (2026-12-16): build ready in 77 s with 56–57 question rounds on the other hunter
during it (sandbox + fast-path + audit + 8 card queries each), 0 failed, worst anon 709–710 MB
of 1,536, 0 kills.
