/**
 * Offline checks for the 23.5 frontend fixes. Runs the REAL web/src modules in
 * Node (bundled with the esbuild that ships inside Vite — no new dependency),
 * with fetch/Response stubbed. Run: node eval/frontend_check.mjs
 */
import { build } from "../web/node_modules/esbuild/lib/main.js";
import { writeFileSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const results = [];
const check = (label, ok, detail = "") => {
  results.push(!!ok);
  console.log(`${ok ? "PASS" : "FAIL"}  ${label}${!ok && detail ? `\n      ${detail}` : ""}`);
};

// ── bundle web/src/api.ts + safeUrl.ts for Node ──────────────────────────────
const dir = mkdtempSync(join(tmpdir(), "hundo-fe-"));
const entry = join(dir, "entry.ts");
writeFileSync(entry, `
export { safeUrl } from "${process.cwd()}/web/src/safeUrl";
export { askStream, apiError, ApiError, isWaking, isPrivateProfile } from "${process.cwd()}/web/src/api";
export { tickKeys } from "${process.cwd()}/web/src/ticks";
export { pickNext, stalledGames, saveHidden } from "${process.cwd()}/web/src/hidden";
`);
const out = join(dir, "bundle.mjs");
await build({
  entryPoints: [entry], outfile: out, bundle: true, format: "esm", platform: "neutral",
  define: { "import.meta.env.VITE_API_URL": '"http://api.test"' },
  logLevel: "silent",
});
const { safeUrl, askStream, apiError, ApiError, isPrivateProfile, tickKeys, pickNext, stalledGames, saveHidden } =
  await import("file://" + out);

// ── (e) safeUrl ──────────────────────────────────────────────────────────────
globalThis.window = { location: { origin: "https://hundoai.vercel.app" } };
for (const [url, want] of [
  ["https://steamcommunity.com/guide", "https://steamcommunity.com/guide"],
  ["http://example.com/a?b=1", "http://example.com/a?b=1"],
  ["javascript:alert(document.cookie)", null],
  ["data:text/html,<script>x</script>", null],
  ["JavaScript:alert(1)", null],
  ["", null], [null, null], ["not a url", null],
]) {
  const got = safeUrl(url);
  check(`safeUrl(${JSON.stringify(url)})`, want === null ? got === null : got === want, `got ${got}`);
}

// ── stub fetch so askStream can be driven ────────────────────────────────────
function sseResponse(frames, { status = 200, headers = {} } = {}) {
  const body = {
    getReader() {
      let i = 0;
      return { read: async () => (i < frames.length
        ? { done: false, value: new TextEncoder().encode(frames[i++]) }
        : { done: true, value: undefined }) };
    },
  };
  return { ok: status < 400, status, body, headers: { get: (k) => headers[k.toLowerCase()] ?? null } };
}
const frame = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

// (b) error body preserved, Retry-After appended
globalThis.fetch = async () => ({
  ok: false, status: 429,
  headers: { get: (k) => (k.toLowerCase() === "retry-after" ? "42" : null) },
  json: async () => ({ detail: "Rate limit reached (15 per min)." }),
});
let err = await askStream("q", "1", [], () => {}).catch((e) => e);
check("429 keeps the server's message", err instanceof ApiError && err.message.includes("Rate limit reached"), err?.message);
check("429 keeps the status + Retry-After", err.status === 429 && err.message.includes("42"), err?.message);

// (b) stream that ends with NO result event must throw, not return {}
globalThis.fetch = async () => sseResponse([frame("progress", { node: "plan" })]);
err = await askStream("q", "1", [], () => {}).catch((e) => e);
check("stream with no result throws (no hollow turn)", err instanceof ApiError, JSON.stringify(err));

// (f) a malformed frame must not kill a good answer
globalThis.fetch = async () => sseResponse([
  frame("progress", { node: "plan" }),
  "event: token\ndata: {bad json\n\n",
  frame("token", { text: "Hel" }),
  frame("token", { text: "lo" }),
  frame("result", { answer: "Hello", route: "analysis" }),
]);
const toks = [];
const nodes = [];
const res = await askStream("q", "1", [], (n) => nodes.push(n), undefined, (t) => toks.push(t));
check("malformed SSE frame is skipped, answer survives", res.answer === "Hello", JSON.stringify(res));
check("…and good token frames still arrive", toks.join("") === "Hello", toks.join(""));
check("…and progress events still arrive", nodes.join(",") === "plan", nodes.join(","));

// multi-line data frames still join per the SSE spec
globalThis.fetch = async () => sseResponse([`event: result\ndata: {"answer":\ndata: "multi"}\n\n`]);
const multi = await askStream("q", "1", [], () => {});
check("multi-line data frame parsed", multi.answer === "multi", JSON.stringify(multi));

// apiError on a non-JSON body falls back to the status line
const e2 = await apiError({ status: 500, headers: { get: () => null }, json: async () => { throw new Error("nope"); } });
check("non-JSON error body → status message", e2.message.includes("500"), e2.message);

// 24.4: what opens the private-profile panel
check("private: /session 403 → panel", isPrivateProfile(new ApiError("anything", 403)));
check("private: a build that failed with the server's private message → panel",
      isPrivateProfile("This Steam profile is private. Set 'Game details' to Public…"));
check("private: the same text inside an Error → panel", isPrivateProfile(new Error("This Steam profile is private.")));
check("private: other failures stay plain errors",
      !isPrivateProfile(new ApiError("No Steam account found", 404)) && !isPrivateProfile("Build failed") &&
      !isPrivateProfile(new ApiError("Rate limit reached", 429)) && !isPrivateProfile(null));

// ── (h) checklist keys: twin achievement names tick separately (24.12) ─────────
{
  const plan = [{ name: "Champ", pct: 90 }, { name: "Solo", pct: 50 }, { name: "Champ", pct: 95 }];
  const road = [plan[1], plan[0], plan[2]].map((a) => ({ name: a.name, rarity_pct: a.pct }));   // other order
  const kp = tickKeys(plan, (a) => a.pct), kr = tickKeys(road, (a) => a.rarity_pct);
  check("ticks: twins get different keys", kp(plan[0]) !== kp(plan[2]));
  check("ticks: the rarer-first twin keeps the plain name (old saved ticks still match)",
        kp(plan[2]) === "Champ" && kp(plan[0]) === "Champ#2" && kp(plan[1]) === "Solo");
  check("ticks: Next up and the roadmap number twins the same way", kr(road[2]) === "Champ" && kr(road[1]) === "Champ#2");
}

// ── 24.18 hidden games ───────────────────────────────────────────────────────
{
  const g = (app, pct, unlocked) => ({ game: `G${app}`, app, pct, unlocked, total: 10, avg: 0, play: 0 });
  const games = [g(1, 90, 9), g(2, 70, 7), g(3, 100, 10), g(4, 0, 0), g(5, 40, 4)];
  check("hidden: next-up replacement = closest unfinished, not hidden", pickNext(games, new Set([1]))?.app === 2);
  check("hidden: finished / untouched games are never the next-up", pickNext([g(3, 100, 10), g(4, 0, 0)], new Set()) === null);
  check("hidden: everything hidden → no next-up", pickNext(games, new Set([1, 2, 5])) === null);
  const st = stalledGames(games, new Set([2]), 6).map((x) => x.app);
  check("hidden: stalled list skips hidden, keeps the server's order (most unlocks first)",
        JSON.stringify(st) === "[1,5]", JSON.stringify(st));
  const store = {};
  globalThis.localStorage = { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); } };
  saveHidden("76561190000000001", [{ app: 570, reason: "dead" }, { app: 10, reason: "skip" }]);
  let sent = null;
  globalThis.fetch = async (_u, init) => { sent = JSON.parse(init.body); return sseResponse([frame("result", { answer: "a" })]); };
  await askStream("q", "76561190000000001", [], () => {});
  check("hidden: questions carry the hidden appids", JSON.stringify(sent?.hidden) === "[570,10]", JSON.stringify(sent));
  await askStream("q", "76561190000000002", [], () => {});
  check("hidden: another profile's list isn't sent", JSON.stringify(sent?.hidden) === "[]", JSON.stringify(sent?.hidden));
}

const passed = results.filter(Boolean).length;
console.log(`\n  ${passed} passed, ${results.length - passed} failed`);
process.exit(passed === results.length ? 0 : 1);
