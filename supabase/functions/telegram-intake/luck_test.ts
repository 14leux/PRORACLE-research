// The luck lines of /rules: they only show sentences a snapshot already holds (worked out in
// Python), say how old it is, say so plainly when there is none or it cannot be read, and never let a luck failure
// stop the reply it is added to. Everything runs on fakes: no network, no clock, no secrets.

import assert from "node:assert/strict";
import { handleRequest } from "./handler.ts";
import { helpText } from "./commands.ts";
import { ageText, type LuckSnapshot, NOT_COMPUTED, parseSnapshot, rulesLuckLines } from "./luck.ts";
import { PostgrestStore } from "./store.ts";
import type { RuleRecord } from "./store.ts";
import { makeKit, NOW, textMessage, webhook } from "./testkit.ts";

type Kit = ReturnType<typeof makeKit>;
const post = (kit: Kit, update: unknown) => handleRequest(webhook(update), kit.deps);
const minutesAgo = (n: number): string => new Date(NOW.getTime() - n * 60000).toISOString();

function snapshot(over: Partial<LuckSnapshot["payload"]> = {}, ageMinutes = 5): LuckSnapshot {
  return {
    computed_at: minutesAgo(ageMinutes),
    payload: {
      version: 1,
      arms: {
        A: { name: "Model pick (A)", settled: 196, line: "Model pick (A): 95 of 196. Not distinguishable from chance." },
        B1: { name: "Rule 1 (B1)", settled: 40, line: "Rule 1 (B1): 21 of 40. Not distinguishable from chance." },
        C: { name: "Draw-forced (C)", settled: 196, line: "Draw-forced (C): 50 of 196. Worse than chance." },
      },
      paired: { B1: "Rule 1 (B1) differs from the model pick on 12: it was right on 5, the model pick on 4, neither on 3. Too early to tell (needs 20 such picks)." },
      slate: { lines: ["Luck check on slates (each fixture once):", "Model pick: 12 of 30."], line: "Model pick: 12 of 30. Too early to tell.", model: 30, market: 0 },
      summary: "Model pick (A): 95 of 196. Not distinguishable from chance. Of 2 paired checks against the model pick, 0 ahead and 0 behind.",
      ...over,
    },
  };
}

const rule = (version: number): RuleRecord => ({
  rule_id: `rule-${version}`,
  version,
  structure: { v: 1, force_draws: { count: version, basis: "draw_score" } },
  source_text: `${version} draws`,
});

Deno.test("the age is said in whole minutes, hours or days and never goes negative", () => {
  const cases: [number, string][] = [[0, "less than a minute"], [1, "1 minute"], [5, "5 minutes"], [60, "1 hour"], [180, "3 hours"], [47 * 60, "47 hours"], [48 * 60, "2 days"], [5 * 24 * 60, "5 days"]];
  for (const [minutes, text] of cases) assert.equal(ageText(minutesAgo(minutes), NOW), text, String(minutes));
  assert.equal(ageText(new Date(NOW.getTime() + 600000).toISOString(), NOW), "just now");
  assert.equal(ageText("not a time", NOW), "just now");
});

Deno.test("a row that is not shaped as a snapshot is never shown", () => {
  assert.ok(parseSnapshot(snapshot()) !== null);
  for (const bad of [null, "x", [], {}, { computed_at: 5, payload: {} }, { computed_at: "t", payload: { summary: "s" } }, { computed_at: "t", payload: { ...snapshot().payload, arms: { A: { line: 5 } } } }, { computed_at: "t", payload: { ...snapshot().payload, slate: { lines: [], line: 5 } } }, { computed_at: "t", payload: { ...snapshot().payload, paired: { B1: 5 } } }]) {
    assert.equal(parseSnapshot(bad), null, JSON.stringify(bad));
  }
});

Deno.test("with no snapshot every surface says it is not computed yet", () => {
  assert.deepEqual(rulesLuckLines(null, NOW, [1]), [NOT_COMPUTED]);
  assert.match(NOT_COMPUTED, /not computed yet/);
});

Deno.test("each active rule gets its paired sentence, or says it has not differed yet", () => {
  const lines = rulesLuckLines(snapshot(), NOW, [1, 3]);
  assert.match(lines[0], /How each rule fares against the model pick, only where they differ \(worked out 5 minutes ago\)/);
  assert.match(lines[1], /^- Rule 1 \(B1\) differs from the model pick on 12/);
  assert.match(lines[2], /^- Rule 3 \(B3\): no paired check yet/);
  assert.deepEqual(rulesLuckLines(snapshot(), NOW, []), []);
});

Deno.test("the luck wording never gives stakes, profit or advice", () => {
  const all = [...rulesLuckLines(snapshot(), NOW, [1]), NOT_COMPUTED].join("\n").toLowerCase();
  for (const word of ["stake", "profit", "bankroll", "should bet", "guaranteed", "back it", "working", "dropping"]) {
    assert.ok(!all.includes(word), word);
  }
});

Deno.test("/rules adds each active rule's paired sentence, and nothing when no rule is active and a snapshot exists", async () => {
  const kit = makeKit();
  kit.store.luck = snapshot();
  await post(kit, textMessage("/rules", { updateId: 9201 }));
  assert.doesNotMatch(kit.tg.sent.at(-1)!.text, /How each rule fares/);
  kit.store.active = [rule(1)];
  await post(kit, textMessage("/rules", { updateId: 9202 }));
  const text = kit.tg.sent.at(-1)!.text;
  assert.match(text, /Active rules \(1 of /);
  assert.match(text, /How each rule fares against the model pick/);
  assert.match(text, /- Rule 1 \(B1\) differs from the model pick on 12/);
  kit.store.luck = null;
  await post(kit, textMessage("/rules", { updateId: 9203 }));
  assert.match(kit.tg.sent.at(-1)!.text, /Luck check: not computed yet/);
});

Deno.test("a luck failure never stops the /rules reply", async () => {
  const kit = makeKit();
  kit.store.failOn = "luckSnapshot";
  kit.store.active = [rule(1)];
  await post(kit, textMessage("/rules", { updateId: 9303 }));
  assert.match(kit.tg.sent.at(-1)!.text, /Active rules \(1 of [^\n]*[\s\S]*Luck check: could not be read this time\./);
});

Deno.test("the help text still fits and no new command was added for the luck check", () => {
  const help = helpText(10);
  assert.ok(help.length <= 4000, `help is ${help.length} characters`);
  assert.doesNotMatch(help, /\/luck/);
});

Deno.test("the store reads the newest snapshot and hides a malformed one", async () => {
  const seen: string[] = [];
  let body: unknown = [{ computed_at: minutesAgo(1), payload: snapshot().payload }];
  const fn = ((url: string | URL | Request) => {
    seen.push(String(url));
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
  }) as typeof fetch;
  const store = new PostgrestStore("https://p.example", "k".repeat(40), fn);
  assert.equal((await store.luckSnapshot())!.payload.arms.A.settled, 196);
  const url = new URL(seen[0]);
  assert.equal(url.pathname, "/rest/v1/luck_snapshots");
  assert.equal(url.searchParams.get("order"), "computed_at.desc");
  assert.equal(url.searchParams.get("limit"), "1");
  body = [{ computed_at: "t", payload: { summary: 5 } }];
  assert.equal(await store.luckSnapshot(), null);
  body = [];
  assert.equal(await store.luckSnapshot(), null);
});
