// Checklist keys. Ticks are saved by name, but some games reuse one name for several
// achievements — those twins ticked together (24.11). The first twin by rarity keeps the
// plain name (ticks saved before this still match); later ones get "#2", "#3". Rarity
// order, not list order, so Next up and the roadmap number the same twin the same way.
export function tickKeys<T extends { name: string }>(items: T[], rarity: (a: T) => number | null | undefined): (a: T) => string {
  const order = items.map((_, i) => i)
    .sort((i, j) => (rarity(items[j]) ?? -1) - (rarity(items[i]) ?? -1) || i - j);
  const seen = new Map<string, number>(), keys = new Map<T, string>();
  for (const i of order) {
    const a = items[i], n = (seen.get(a.name) ?? 0) + 1;
    seen.set(a.name, n);
    keys.set(a, n === 1 ? a.name : `${a.name}#${n}`);
  }
  return (a) => keys.get(a) ?? a.name;
}
