import type { LibGame } from "./types";

// Games the player hid from their plan (24.18) — dead servers or just not
// interested. Kept in this browser per profile, like checklist ticks; sent with
// every question so the AI and the fast answers skip them too.
export type HideReason = "dead" | "skip";
export interface Hidden { app: number; reason: HideReason }

const key = (steamId: string) => `hundo_hidden_${steamId}`;

export function loadHidden(steamId: string): Hidden[] {
  try {
    const v = JSON.parse(localStorage.getItem(key(steamId)) || "[]");
    return Array.isArray(v) ? v.filter((h) => Number.isInteger(h?.app) && h.app > 0) : [];
  } catch { return []; }   // private mode / blocked storage
}

export function saveHidden(steamId: string, list: Hidden[]): void {
  try { localStorage.setItem(key(steamId), JSON.stringify(list)); } catch { /* ignore */ }
}

// Appids for /ask — capped like the server (it trims to 500 anyway).
export const hiddenAppids = (steamId: string): number[] => loadHidden(steamId).map((h) => h.app).slice(0, 500);

// The next-up game when the server's pick is hidden: same rule as the server's
// curator "closest" (library._curator) — 0 < pct < 100, highest completion.
export function pickNext(games: LibGame[], hidden: Set<number>): LibGame | null {
  let best: LibGame | null = null;
  for (const g of games) {
    if (hidden.has(g.app) || !(g.pct > 0 && g.pct < 100)) continue;
    if (!best || g.pct > best.pct) best = g;
  }
  return best;
}

// "Where you stalled" without the hidden games: the server's rule (started games,
// most unlocks first), refilled from the whole library so the list stays full.
export function stalledGames(games: LibGame[], hidden: Set<number>, n: number): LibGame[] {
  return games.filter((g) => !hidden.has(g.app) && g.pct > 0 && g.pct < 100)
    .sort((a, b) => b.unlocked - a.unlocked).slice(0, n);
}
