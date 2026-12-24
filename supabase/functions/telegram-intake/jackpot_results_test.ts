// The results screenshot: a made-up image is "read" by the fake vision, matched to a made-up card and stored.

import assert from "node:assert/strict";
import { handleRequest } from "./handler.ts";
import { matchResults, wantsResults } from "./jackpot_results.ts";
import { fileMessage, makeKit, NOW, row, webhook } from "./testkit.ts";

const DAY = 24 * 60 * 60 * 1000;
const kickoff = new Date(NOW.getTime() - DAY).toISOString();
const card = () => ({
  intakeId: "card-1",
  receivedAt: new Date(NOW.getTime() - 2 * DAY).toISOString(),
  rows: Array.from({ length: 17 }, (_, i) => ({ position: i + 1, home: `Home ${i + 1}`, away: `Away ${i + 1}`, kickoffAt: kickoff })),
});
const finished = (n: number, home: number, away: number) => ({ ...row(`Home ${n}`, `Away ${n}`), home_score: home, away_score: away });

Deno.test("the word result asks for the results path, unless ticket or slate is there too", () => {
  assert.equal(wantsResults("result"), true);
  assert.equal(wantsResults("Jackpot RESULTS"), true);
  assert.equal(wantsResults("ticket results"), false);
  assert.equal(wantsResults("ticket"), false);
  assert.equal(wantsResults(undefined), false);
});

Deno.test("a results screenshot is read, matched to the card and stored once", async () => {
  const kit = makeKit();
  kit.store.cards = [card()];
  kit.setVision({ fixtures: [finished(1, 2, 0), finished(2, 1, 1), finished(3, 0, 3), row("Home 4", "Away 4")] });
  await handleRequest(webhook(fileMessage("photo", { caption: "result", updateId: 1 })), kit.deps);
  assert.equal(kit.visionCalls.length, 1);
  assert.deepEqual(kit.store.found.map((f) => [f.position, f.outcome, f.source]), [
    [1, "HOME_WIN", "screenshot"], [2, "DRAW", "screenshot"], [3, "AWAY_WIN", "screenshot"],
  ]);
  assert.match(kit.tg.sent.at(-1)!.text, /Read 3 results.*\(3 new\): 1 2-0, 2 1-1, 3 0-3/);
  assert.equal(kit.store.intakes.length, 0, "no ticket is made from a results page");
  await handleRequest(webhook(fileMessage("photo", { caption: "result", updateId: 2 })), kit.deps);
  assert.equal(kit.store.found.length, 3);
});

Deno.test("a second screenshot replaces a misread score and says what changed", async () => {
  const kit = makeKit();
  kit.store.cards = [card()];
  kit.setVision({ fixtures: [finished(1, 2, 0), finished(2, 1, 1), finished(3, 0, 3)] });
  await handleRequest(webhook(fileMessage("photo", { caption: "result", updateId: 1 })), kit.deps);
  assert.doesNotMatch(kit.tg.sent.at(-1)!.text, /Corrected/);
  kit.setVision({ fixtures: [finished(1, 2, 0), finished(2, 1, 2), finished(3, 0, 3)] });
  await handleRequest(webhook(fileMessage("photo", { caption: "result", updateId: 2 })), kit.deps);
  assert.deepEqual(kit.store.found.map((f) => [f.position, f.home_score, f.away_score, f.outcome]), [
    [1, 2, 0, "HOME_WIN"], [2, 1, 2, "AWAY_WIN"], [3, 0, 3, "AWAY_WIN"],
  ]);
  const reply = kit.tg.sent.at(-1)!.text;
  assert.match(reply, /\(0 new, 1 corrected\)/);
  assert.match(reply, /Corrected: match 2 was 1-1, now 1-2\./);
  assert.match(reply, /does not by itself send a new result message/);
});

Deno.test("a score that cannot be replaced is reported as kept, not as stored", async () => {
  const kit = makeKit();
  kit.store.cards = [card()];
  kit.setVision({ fixtures: [finished(1, 2, 0), finished(2, 1, 1), finished(3, 0, 3)] });
  await handleRequest(webhook(fileMessage("photo", { caption: "result", updateId: 1 })), kit.deps);
  kit.store.updateRefused = true;
  kit.setVision({ fixtures: [finished(1, 2, 0), finished(2, 1, 2), finished(3, 0, 3)] });
  await handleRequest(webhook(fileMessage("photo", { caption: "result", updateId: 2 })), kit.deps);
  assert.equal(kit.store.found[1].away_score, 1);
  const reply = kit.tg.sent.at(-1)!.text;
  assert.match(reply, /Not replaced: match 2 stays 1-1\./);
  assert.doesNotMatch(reply, /Corrected/);
});

Deno.test("scores that fit no card, or a card read after kickoff, store nothing", async () => {
  const late = { ...card(), receivedAt: NOW.toISOString() };
  const rows = [finished(1, 1, 0), finished(2, 1, 0), finished(3, 1, 0)];
  const parsed = rows.map((r) => ({ ...r, kickoff_at: null, home_odds: null, draw_odds: null, away_odds: null }));
  assert.equal(matchResults([late], parsed, NOW), null);
  assert.equal(matchResults([card()], parsed.slice(0, 2), NOW), null, "fewer than three matches is not a card");
  const kit = makeKit();
  kit.store.cards = [late];
  kit.setVision({ fixtures: rows });
  await handleRequest(webhook(fileMessage("photo", { caption: "results" })), kit.deps);
  assert.equal(kit.store.found.length, 0);
  assert.match(kit.tg.sent.at(-1)!.text, /Nothing was stored/);
});

Deno.test("before the migration the bot says so", async () => {
  const kit = makeKit();
  kit.store.cards = [card()];
  kit.store.foundTableMissing = true;
  kit.setVision({ fixtures: [finished(1, 1, 0), finished(2, 1, 0), finished(3, 1, 0)] });
  await handleRequest(webhook(fileMessage("photo", { caption: "result" })), kit.deps);
  assert.match(kit.tg.sent.at(-1)!.text, /not switched on yet/);
});
