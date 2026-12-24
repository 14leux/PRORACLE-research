// The last backup for jackpot results: a screenshot of the finished results page, sent with the caption
// "result". The scores read from it are matched by team names to a stored 17-match card and written to
// jackpot_found_results, apart from the results provider's table. Nothing is frozen, reviewed or counted here.

import { looselySame, normalizeTeam } from "./matching.ts";
import type { ParsedRow } from "./vision.ts";

export interface JackpotCard {
  intakeId: string;
  receivedAt: string;
  rows: { position: number; home: string; away: string; kickoffAt: string | null }[];
}

export interface FoundResult {
  intake_id: string;
  position: number;
  source: "screenshot";
  home_score: number;
  away_score: number;
  outcome: "HOME_WIN" | "DRAW" | "AWAY_WIN";
}

/** What saving did: rows added, scores replaced, and differing scores that could not be replaced. */
export interface SavedResults {
  added: number;
  corrected: { position: number; was: string; now: string }[];
  kept: { position: number; was: string }[];
}

export const MIN_CARD_MATCHES = 3;
const MATCH_OVER_MS = 2 * 60 * 60 * 1000;
const CARD_AGE_MS = 14 * 24 * 60 * 60 * 1000;

/** True for the word result or results in a caption that names neither ticket nor slate. */
export function wantsResults(caption: string | undefined): boolean {
  const words = new Set((caption ?? "").toLowerCase().match(/[a-z]+/g) ?? []);
  return (words.has("result") || words.has("results")) && !words.has("ticket") && !words.has("slate");
}

const same = (a: string, b: string) => {
  const x = normalizeTeam(a);
  const y = normalizeTeam(b);
  return x === y || looselySame(x, y);
};

/**
 * The card these scores belong to (the one most of them fit, then the latest read) and the results to store.
 * Only cards read before their first kickoff count, and only matches that kicked off over two hours ago.
 */
export function matchResults(cards: readonly JackpotCard[], rows: readonly ParsedRow[], now: Date): FoundResult[] | null {
  const scored = rows.filter((r) => typeof r.home_score === "number" && typeof r.away_score === "number");
  let best: { receivedAt: string; found: FoundResult[] } | null = null;
  for (const card of cards) {
    const kickoffs = card.rows.map((r) => (r.kickoffAt ? Date.parse(r.kickoffAt) : NaN));
    if (card.rows.length !== 17 || kickoffs.some(Number.isNaN)) continue;
    const first = Math.min(...kickoffs);
    if (Date.parse(card.receivedAt) >= first || now.getTime() - first > CARD_AGE_MS) continue;
    const found: FoundResult[] = [];
    for (const [index, row] of card.rows.entries()) {
      if (now.getTime() - kickoffs[index] < MATCH_OVER_MS) continue;
      const hits = scored.filter((r) => same(r.home_team, row.home) && same(r.away_team, row.away));
      if (hits.length !== 1) continue;
      const home = hits[0].home_score as number;
      const away = hits[0].away_score as number;
      found.push({
        intake_id: card.intakeId,
        position: row.position,
        source: "screenshot",
        home_score: home,
        away_score: away,
        outcome: home > away ? "HOME_WIN" : home < away ? "AWAY_WIN" : "DRAW",
      });
    }
    if (
      found.length >= MIN_CARD_MATCHES &&
      (best === null || found.length > best.found.length ||
        (found.length === best.found.length && card.receivedAt > best.receivedAt))
    ) {
      best = { receivedAt: card.receivedAt, found };
    }
  }
  return best === null ? null : best.found;
}
