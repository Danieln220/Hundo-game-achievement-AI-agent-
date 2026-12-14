"""Sandbox containment checks (Steps 3 / 9.5 / 23.1). Offline; needs no LLM.
Run:  py eval/test_sandbox.py      (exit code 1 on any failure)

Covers the two probes from the 2026-09 review (file read + URL fetch through
pandas), the dunder/tofile AST gate, the env allowlist, print capture, and the
legitimate paths that must keep working (analysis, to_csv() → string).
"""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.sandbox import run_user_code, child_env, parse_output  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent
_results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    _results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"\n      {detail}" if detail and not ok else ""))


def run(code: str):
    return run_user_code(code, {})


# ── legitimate paths keep working ─────────────────────────────────────────────
r, e = run("result = games.shape[0]")
check("analysis: known-good snippet returns a result", r is not None and e is None, f"r={r!r} e={e!r}")

r, e = run("result = games.head(2).to_csv()")
check("analysis: to_csv() to a STRING still works", r is not None and e is None, f"e={e!r}")

r, e = run("import json\nresult = json.dumps({'n': int(achievements.shape[0])})")
check("analysis: allowlisted import (json) works", r is not None and e is None, f"e={e!r}")

r, e = run("print('noise before the envelope')\nresult = 7")
check("output: print() is captured, result survives", r == "7" and e is None, f"r={r!r} e={e!r}")

r, e = run("print('only printed')")
check("output: print-only code gets the assign-to-result hint",
      e is not None and "print()" in e, f"e={e!r}")

r, e = run("result = games['nonexistent_col']")
check("error: runtime error is reported", e is not None, f"r={r!r}")

r, e = run("x = 1 + 1")
check("error: no result variable is reported", e is not None, f"r={r!r}")

# ── containment ───────────────────────────────────────────────────────────────
r, e = run("result = pd.read_csv('requirements.txt', sep='\\x01', header=None, engine='python').to_string()")
check("blocked: pandas file read (review probe #1)", e is not None and "disabled" in e, f"r={str(r)[:80]!r} e={e!r}")

r, e = run("result = pd.read_csv('https://example.com/', sep='\\x01', header=None, engine='python').shape")
check("blocked: pandas URL fetch (review probe #2)", e is not None and "disabled" in e, f"r={r!r} e={e!r}")

r, e = run("result = pd.io.parsers.readers.read_csv('requirements.txt').shape")
check("blocked: deep pandas reader path (bypasses top-level wrapper)", e is not None, f"r={r!r}")

r, e = run("result = np.loadtxt('requirements.txt', dtype=str).shape")
check("blocked: numpy file read", e is not None, f"r={r!r}")

probe = _ROOT / "sandbox_probe.csv"
probe.unlink(missing_ok=True)
r, e = run("games.to_csv('sandbox_probe.csv')\nresult = 'written'")
check("blocked: pandas file WRITE", e is not None and not probe.exists(), f"r={r!r} e={e!r} exists={probe.exists()}")
probe.unlink(missing_ok=True)

r, e = run("result = ().__class__.__base__.__subclasses__()")
check("blocked: dunder class-hierarchy escape (AST gate)",
      e is not None and "not allowed" in e and "__" in e, f"e={e!r}")

r, e = run("np.arange(3).tofile('probe.bin')\nresult = 1")
check("blocked: ndarray.tofile (C-level write, AST gate)", e is not None and "tofile" in e, f"e={e!r}")
(_ROOT / "probe.bin").unlink(missing_ok=True)

r, e = run("import os\nresult = os.getcwd()")
check("blocked: import os", e is not None and "not allowed" in e, f"e={e!r}")

r, e = run("import matplotlib\nresult = 1")
check("blocked: matplotlib no longer importable in the sandbox", e is not None, f"r={r!r}")

# ── env scrub ─────────────────────────────────────────────────────────────────
env = child_env()
secret_names = {"STEAM_API_KEY", "LLM_API_KEY", "TAVILY_API_KEY", "SUPABASE_URL",
                "SUPABASE_SERVICE_KEY", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN",
                "LANGSMITH_API_KEY"}
leaked = sorted(k for k in env if k in secret_names
                or k.endswith(("_KEY", "_TOKEN", "_SECRET", "_URL", "_PASSWORD")))
check("env: no secret-shaped variable reaches the child", not leaked, f"leaked={leaked}")
check("env: sandbox marker + limits present",
      env.get("HUNDO_SANDBOX") == "1" and "HUNDO_EXEC_MEMORY_MB" in env, f"env={sorted(env)}")
check("env: nothing beyond the allowlist + HUNDO_* is forwarded",
      all(k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "LANG", "LC_ALL") or k.startswith("HUNDO_") for k in env),
      f"env={sorted(env)}")

# ── output protocol (pure function) ───────────────────────────────────────────
r, e = parse_output('junk line\n{"result": "42"}\n', "", 0)
check("protocol: last line wins over leading noise", r == "42" and e is None, f"r={r!r} e={e!r}")
r, e = parse_output("", "Killed", 137)
check("protocol: no envelope + nonzero exit = crash error", e is not None and "crashed" in e, f"e={e!r}")

# ── 24.8: no module objects — every escape found 2026-11-29 ──────────────────
_ESCAPES = {
    "os via pandas internals (pd.io.common.os)":      "result = pd.io.common.os.getcwd()",
    "os via numpy private module":                    "result = np.testing._private.utils.os.getcwd()",
    "pyarrow file read via pandas internals":         "result = pd.core.arrays.arrow.array.pa.OSFile('requirements.txt').read(20)",
    "pyarrow file write via pandas internals":        "pa = pd.core.arrays.arrow.array.pa\nresult = pa.OSFile('probe_should_not_exist.txt', 'w')",
    "sys via statistics":                             "import statistics\nresult = statistics.sys.modules['os'].getcwd()",
    "sys via fractions":                              "import fractions\nresult = fractions.sys.modules['os'].getcwd()",
    "sys via re.enum":                                "import re\nresult = re.enum.sys.modules['os'].getcwd()",
    "json submodules (json.decoder.re)":              "result = json.decoder.re",
    "import pandas.io.common":                        "import pandas.io.common\nresult = pandas.io.common.os.getcwd()",
    "from pandas.io import common":                   "from pandas.io import common\nresult = common.os.getcwd()",
    "from pandas import io (sys.modules fallback)":   "from pandas import io\nresult = io.common.os.getcwd()",
    "from <deep module> import <non-module name>":    "from pandas.io.common import get_handle\nresult = str(get_handle)",
    "import a.b.c as x (IMPORT_FROM chain)":          "import pandas.io.common as c\nresult = c.os.getcwd()",
    "re-imported pandas is a view too":               "import pandas as p2\nresult = p2.io.common.os.getcwd()",
    "relative import":                                "from . import x\nresult = 1",
    "private attribute on a DataFrame":               "result = str(games._mgr)",
    "module view is read-only":                       "pd.DataFrame = None\nresult = 1",
}
for label, code in _ESCAPES.items():
    r, e = run(code)
    check(f"blocked: {label}", e is not None and r is None, f"r={str(r)[:80]!r} e={e!r}")
check("blocked: the pyarrow write probe created no file", not (_ROOT / "probe_should_not_exist.txt").exists())

_LEGIT = {
    "np.random.default_rng":            "result = int(np.random.default_rng(0).integers(1, 5))",
    "pd.api.types.is_numeric_dtype":    "result = pd.api.types.is_numeric_dtype(games['playtime'])",
    "pd.offsets.MonthEnd":              "result = str(pd.Timestamp('2024-01-10') + pd.offsets.MonthEnd(1))",
    "from pandas import DataFrame":     "from pandas import DataFrame\nresult = len(DataFrame({'a': [1, 2]}))",
    "from numpy.random import default_rng": "from numpy.random import default_rng\nresult = int(default_rng(1).integers(0, 3))",
    "`_` loop variable still allowed":  "n = 0\nfor _, row in games.head(3).iterrows():\n    n += 1\nresult = n",
    "np.where / pd.to_datetime / json": "x = np.where(games['playtime'] > 0, 1, 0).sum()\nt = pd.to_datetime(player_unlocks['unlock_time'], unit='s')\nresult = json.dumps({'x': int(x), 'n': len(t)})",
    "isinstance against pd.DataFrame":  "result = isinstance(games, pd.DataFrame)",
}
for label, code in _LEGIT.items():
    r, e = run(code)
    check(f"still works: {label}", r is not None and e is None, f"e={e!r}")

# ── 24.8: unprivileged child (OS layer) ───────────────────────────────────────
import agent.sandbox as _sb  # noqa: E402
_real_geteuid = getattr(os, "geteuid", None)
try:
    os.geteuid = lambda: 1000
    check("drop: not root → nothing to drop (local dev)", _sb.drop_privileges() == {})
    os.geteuid = lambda: 0
    d = _sb.drop_privileges()
    check("drop: root → child runs as an unprivileged uid/gid, no extra groups",
          d is not None and d.get("user") not in (None, 0) and d.get("extra_groups") == [], f"{d!r}")
    real_user, _sb._UNPRIVILEGED_USER = _sb._UNPRIVILEGED_USER, "no-such-user-hundo"
    try:
        check("drop: root without the user → None (fail closed)", _sb.drop_privileges() is None)
        r, e = run("result = 1")
        check("drop: fail-closed refuses to run code", r is None and e is not None and "misconfigured" in e, f"e={e!r}")
    finally:
        _sb._UNPRIVILEGED_USER = real_user
finally:
    if _real_geteuid:
        os.geteuid = _real_geteuid

if _real_geteuid and _real_geteuid() == 0 and Path("/proc/self/environ").exists():
    # Real Linux-as-root run (the Docker image): prove the dropped child can't read
    # the parent's environment, independent of the Python-level layers.
    import subprocess  # noqa: E402
    os.environ["HUNDO_PROBE_SECRET"] = "s3cret"
    p = subprocess.run([sys.executable, "-c",
                        f"print(open('/proc/{os.getpid()}/environ', 'rb').read().count(b's3cret'))"],
                       capture_output=True, text=True, **_sb.drop_privileges())
    check("drop (Linux root): child cannot read the parent's /proc/<pid>/environ",
          p.returncode != 0 and "Permission" in p.stderr, f"rc={p.returncode} out={p.stdout!r} err={p.stderr[-120:]!r}")
    r, e = run("result = 1")
    check("drop (Linux root): sandbox still runs code as nobody", r == "1", f"e={e!r}")
else:
    print("SKIP  drop (Linux root): not running as root on Linux — run inside the Docker image")

# ── 24.7b: one heavy child at a time ─────────────────────────────────────────
import threading  # noqa: E402
from data_layer.snapshot import HEAVY_CHILD_SLOT  # noqa: E402
spans = []
def timed():
    t0 = time.time(); r, e = run("import time\ntime.sleep(1)\nresult = 1"); spans.append((t0, time.time(), r, e))
ts = [threading.Thread(target=timed) for _ in range(2)]
[t.start() for t in ts]; [t.join() for t in ts]
(a0, a1, ra, ea), (b0, b1, rb, eb) = sorted(spans, key=lambda x: x[1])
check("slot: two concurrent runs both succeed, one after the other",
      ra == "1" and rb == "1" and b1 - min(a0, b0) >= 2.0, f"{spans}")
HEAVY_CHILD_SLOT.acquire()
real_timeout = _sb.EXEC_TIMEOUT_SECONDS
_sb.EXEC_TIMEOUT_SECONDS = 0.2        # wait 0.4 s for the slot, then give up
try:
    r, e = run("result = 1")
finally:
    _sb.EXEC_TIMEOUT_SECONDS = real_timeout
    HEAVY_CHILD_SLOT.release()
check("slot: a run that can't get the slot reports 'busy' (no crash, no extra child)",
      r is None and e is not None and "busy" in e, f"e={e!r}")
r, e = run("result = 2")
check("slot: released after a busy refusal and after timeouts — next run works", r == "2", f"e={e!r}")

# ── 24.7b-2: the child reads the MEMORY-MAPPED frames ────────────────────────
# A snapshot dir holding ONLY the mapped files (no parquet, no JSON): if the child
# couldn't open them (e.g. as `nobody`) it would silently see an empty library.
import json, shutil, tempfile  # noqa: E402
from data_layer.frames import write_mapped, version_of  # noqa: E402
_mdir = Path(tempfile.mkdtemp(prefix="hundo_mapped_"))
try:
    (_mdir / "owned_games.json").write_text(json.dumps({"response": {"games": [
        {"appid": 7, "name": "G", "playtime_forever": 60}]}}))
    (_mdir / "schemas.json").write_text(json.dumps({"7": {"game": {"availableGameStats": {"achievements": [
        {"name": "A1", "displayName": "First", "description": "defeat the boss", "hidden": 0},
        {"name": "A2", "displayName": "Second", "description": "collect all", "hidden": 1}]}}}}))
    (_mdir / "achievements.json").write_text(json.dumps({"7": {"playerstats": {"achievements": [
        {"apiname": "A1", "achieved": 1, "unlocktime": 1700000000}, {"apiname": "A2", "achieved": 0}]}}}))
    (_mdir / "global_pct.json").write_text("{}")
    write_mapped(_mdir, version_of(_mdir))
    for f in ("schemas.json", "achievements.json", "global_pct.json"):
        (_mdir / f).unlink()
    os.chmod(_mdir, 0o755)                       # like a real snapshot dir (mkdir + umask 022)
    for f in _mdir.iterdir():
        os.chmod(f, 0o644)
    real_lsd = _sb.local_snapshot_dir
    _sb.local_snapshot_dir = lambda sid: _mdir
    try:
        r, e = run("result = (len(achievements), int(achievements['description'].str.contains('boss').sum()), "
                   "int(player_unlocks['achieved'].sum()))")
        check("mapped frames: the child reads them (also as nobody in the image)", r == "(2, 1, 1)", f"r={r!r} e={e!r}")
        r, e = run("achievements.loc[0, 'display_name'] = 'x'\nachievements['rarity_pct'] = 1.0\n"
                   "player_unlocks.loc[player_unlocks['achieved'], 'unlock_time'] = 0\n"
                   "result = achievements.loc[0, 'display_name'] + str(int(player_unlocks['unlock_time'].sum()))")
        check("mapped frames: user code can still modify them (copy-on-write, never the file)", r == "x0", f"r={r!r} e={e!r}")
        r, e = run("result = open('" + str(_mdir / "achievements.arrow") + "', 'rb').read(4)")
        check("mapped frames: the file itself stays behind the open() chokepoint", r is None and e is not None, f"r={r!r}")
    finally:
        _sb.local_snapshot_dir = real_lsd
finally:
    shutil.rmtree(_mdir, ignore_errors=True)

# ── timeout ───────────────────────────────────────────────────────────────────
t0 = time.time()
r, e = run("import time\ntime.sleep(999)")
check("timeout: sleep(999) is killed", e is not None and "timed out" in e, f"e={e!r}")
print(f"      (timeout fired in {time.time() - t0:.1f}s)")

print()
passed, total = sum(_results), len(_results)
print(f"  {passed} passed, {total - passed} failed")
sys.exit(0 if passed == total else 1)
