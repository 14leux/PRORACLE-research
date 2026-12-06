// Shows the stored luck snapshot (the table proracle.luck_snapshots, written by proracle.luck_snapshot).
// Every sentence about luck was worked out in Python and stored; this file only picks sentences and adds how
// old the snapshot is. There is no statistics code here: no shuffles, no bands, no tests. Fixed templates,
// counts and sentences only; never stakes, profit or advice.

export interface LuckArm {
  name: string;
  settled: number;
  line: string;
}

export interface LuckPayload {
  version: number;
  arms: Record<string, LuckArm>;
  paired: Record<string, string>;
  slate: { lines: string[]; line: string; model: number; market: number };
  summary: string;
}

export interface LuckSnapshot {
  computed_at: string;
  payload: LuckPayload;
}

export const NOT_COMPUTED = "Luck check: not computed yet. It is worked out when results arrive, so check back later.";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** A stored row as a snapshot, or null when it is not shaped as expected (never a half message). */
export function parseSnapshot(row: unknown): LuckSnapshot | null {
  if (!isRecord(row) || typeof row.computed_at !== "string" || !isRecord(row.payload)) return null;
  const p = row.payload;
  if (typeof p.summary !== "string" || !isRecord(p.arms) || !isRecord(p.paired) || !isRecord(p.slate)) return null;
  if (!Array.isArray(p.slate.lines) || typeof p.slate.line !== "string") return null;
  for (const arm of Object.values(p.arms)) {
    if (!isRecord(arm) || typeof arm.line !== "string") return null;
  }
  for (const line of Object.values(p.paired)) {
    if (typeof line !== "string") return null;
  }
  return row as unknown as LuckSnapshot;
}

/** "less than a minute", "5 minutes", "3 hours", "2 days": how long ago the snapshot was worked out. */
export function ageText(computedAt: string, now: Date): string {
  const ms = now.getTime() - Date.parse(computedAt);
  if (!Number.isFinite(ms) || ms < 0) return "just now";
  const minutes = Math.floor(ms / 60000);
  if (minutes < 1) return "less than a minute";
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? "" : "s"}`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} hour${hours === 1 ? "" : "s"}`;
  const days = Math.floor(hours / 24);
  return `${days} days`;
}

const stamp = (s: LuckSnapshot, now: Date): string => `(worked out ${ageText(s.computed_at, now)} ago)`;

/** One luck sentence per arm, all tickets together (the snapshot counts each fixture once per arm). */
export function scoreboardLuckLines(s: LuckSnapshot | null, now: Date): string[] {
  if (s === null) return [NOT_COMPUTED];
  const labels = Object.keys(s.payload.arms);
  if (labels.length === 0) return [`Luck check ${stamp(s, now)}: no settled ticket picks yet.`];
  return [
    `Luck check, all tickets together, each fixture once per arm ${stamp(s, now)}. A hit rate is only better than chance when it says so below:`,
    ...labels.map((label) => `- ${s.payload.arms[label].line}`),
  ];
}

/** For each active rule: how it fares against the model pick where the two differ. */
export function rulesLuckLines(s: LuckSnapshot | null, now: Date, versions: readonly number[]): string[] {
  if (s === null) return [NOT_COMPUTED];
  if (versions.length === 0) return [];
  const lines = [`How each rule fares against the model pick, only where they differ ${stamp(s, now)}:`];
  for (const v of versions) {
    const label = `B${v}`;
    lines.push(`- ${s.payload.paired[label] ?? `Rule ${v} (${label}): no paired check yet, it has not differed from the model pick on a settled pick.`}`);
  }
  return lines;
}

/** The plain-language summary's luck lines: one summary line and one slate line. */
export function eli5LuckLines(s: LuckSnapshot | null, now: Date): string[] {
  if (s === null) return [NOT_COMPUTED];
  return [`Luck check ${stamp(s, now)}: ${s.payload.summary}`, `Slates: ${s.payload.slate.line}`];
}
