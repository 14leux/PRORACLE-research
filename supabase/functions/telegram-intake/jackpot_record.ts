// /record: the jackpot cards counted so far, scored as the result messages score them (proracle/jackpot_run.py):
// a fully priced 17-row read sent before its first kickoff, one per slate, one row of favourites for 13, 16 and
// 17 matches. A card counts only when all 17 results are known. Pure functions; the store supplies the rows.

export const SIZES = [13, 16, 17] as const;
const MATCHES = 17;
/** Cards whose last kickoff is before this predate the jackpot messages. */
export const ACTIVATION = Date.parse("2026-12-25T00:00:00Z");
const CARD_REVIEWS = [10, 30] as const;
const SHOWN_CARDS = 10;

export interface RecordRow {
  position: number;
  home: string;
  away: string;
  kickoffAt: string | null;
  odds: readonly (number | null)[];
  fixtureId: string | null;
}

export interface RecordRead {
  intakeId: string;
  receivedAt: string;
  rows: readonly RecordRow[];
}

export interface RecordData {
  reads: readonly RecordRead[];
  /** fixture id to HOME_WIN, DRAW or AWAY_WIN */
  results: ReadonlyMap<string, string>;
  found: readonly { intakeId: string; position: number; source: string; outcome: string }[];
}

interface Card {
  intakeId: string;
  receivedAt: number;
  lastKickoff: number;
  rows: readonly RecordRow[];
}

export interface CardScore {
  lastKickoff: number;
  known: number;
  /** size to right picks and the number the prices expected */
  sizes: Record<number, { right: number; expected: number }>;
}

const CODES: Record<string, number> = { HOME_WIN: 0, DRAW: 1, AWAY_WIN: 2 };

/** The one row for `size` matches: the strongest favourites, a tie going to the later match, as the Python does. */
export function favouriteRow(odds: readonly (readonly number[])[], size: number): { index: number; pick: number; chance: number }[] {
  const picks = odds.map((prices, index) => {
    const inverse = prices.map((p) => 1 / p);
    const total = inverse[0] + inverse[1] + inverse[2];
    const chances = inverse.map((x) => x / total);
    const pick = [0, 1, 2].reduce((best, j) => (chances[j] > chances[best] ? j : best), 0);
    return { index, pick, chance: chances[pick] };
  });
  return picks.sort((a, b) => b.chance - a.chance || b.index - a.index).slice(0, size);
}

function cardsFrom(reads: readonly RecordRead[]): Card[] {
  const bySlate = new Map<string, Card>();
  for (const read of reads) {
    if (read.rows.length !== MATCHES) continue;
    const rows = [...read.rows].sort((a, b) => a.position - b.position);
    const complete = rows.every((r) =>
      r.home.trim() !== "" && r.away.trim() !== "" && r.kickoffAt !== null &&
      r.odds.length === 3 && r.odds.every((o) => o !== null && o > 1)
    );
    if (!complete) continue;
    const kickoffs = rows.map((r) => Date.parse(r.kickoffAt as string));
    const receivedAt = Date.parse(read.receivedAt);
    if (!(receivedAt < Math.min(...kickoffs))) continue;
    const slate = rows.map((r) => `${r.home.trim()}|${r.away.trim()}`.toUpperCase()).sort().join("\n");
    const card = { intakeId: read.intakeId, receivedAt, lastKickoff: Math.max(...kickoffs), rows };
    const held = bySlate.get(slate);
    if (!held || card.receivedAt > held.receivedAt) bySlate.set(slate, card);
  }
  return [...bySlate.values()].filter((c) => c.lastKickoff >= ACTIVATION).sort((a, b) => a.lastKickoff - b.lastKickoff);
}

export function scoreCards(data: RecordData): CardScore[] {
  return cardsFrom(data.reads).map((card) => {
    const outcomes = card.rows.map((row) => {
      const stored = row.fixtureId === null ? undefined : data.results.get(row.fixtureId);
      if (stored !== undefined && stored in CODES) return CODES[stored];
      const mine = data.found.filter((f) => f.intakeId === card.intakeId && f.position === row.position);
      // A screenshot of the bookmaker's own page wins over the web.
      const found = mine.find((f) => f.source === "screenshot") ?? mine[0];
      return found && found.outcome in CODES ? CODES[found.outcome] : null;
    });
    const odds = card.rows.map((r) => r.odds as number[]);
    const sizes: CardScore["sizes"] = {};
    for (const size of SIZES) {
      const row = favouriteRow(odds, size);
      sizes[size] = {
        right: row.filter((p) => outcomes[p.index] === p.pick).length,
        expected: row.reduce((sum, p) => sum + p.chance, 0),
      };
    }
    return { lastKickoff: card.lastKickoff, known: outcomes.filter((o) => o !== null).length, sizes };
  });
}

const day = (at: number): string =>
  new Date(at + 3 * 3_600_000).toLocaleDateString("en-GB", { day: "numeric", month: "long", timeZone: "UTC" });

export function recordText(data: RecordData, now: Date): string {
  const cards = scoreCards(data);
  if (cards.length === 0) {
    return "No jackpot card to count yet. Send the 17-match card with the caption ticket before its first kickoff.";
  }
  const full = cards.filter((c) => c.known === MATCHES);
  const goal = CARD_REVIEWS.find((n) => full.length < n) ?? CARD_REVIEWS[CARD_REVIEWS.length - 1];
  const lines = [`Jackpot record: ${full.length}/${goal} complete cards (only cards with all 17 results count)`];
  if (full.length > 0) {
    lines.push("One row of favourites:");
    for (const size of SIZES) {
      const rights = full.map((c) => c.sizes[size].right);
      const mean = (xs: number[]) => xs.reduce((a, b) => a + b, 0) / xs.length;
      lines.push(
        `${size} matches: best ${Math.max(...rights)}/${size}, average ${mean(rights).toFixed(1)} ` +
          `(prices expected ${mean(full.map((c) => c.sizes[size].expected)).toFixed(1)})`,
      );
    }
  }
  lines.push("", "Cards:");
  for (const card of cards.slice(-SHOWN_CARDS)) {
    const scores = SIZES.map((size) => `${card.sizes[size].right}/${size}`).join(", ");
    lines.push(
      card.known === MATCHES
        ? `${day(card.lastKickoff)}: ${scores}`
        : card.lastKickoff > now.getTime()
        ? `${day(card.lastKickoff)}: not finished yet`
        : `${day(card.lastKickoff)}: ${card.known} of 17 results known, not counted`,
    );
  }
  if (cards.length > SHOWN_CARDS) lines.push(`and ${cards.length - SHOWN_CARDS} earlier`);
  return lines.join("\n");
}
