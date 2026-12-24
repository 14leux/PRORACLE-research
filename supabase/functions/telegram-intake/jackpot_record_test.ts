import assert from "node:assert/strict";
import { favouriteRow, type RecordData, type RecordRead, recordText, scoreCards } from "./jackpot_record.ts";
import cases from "./jackpot_record_cases.json" with { type: "json" };
import { COMMANDS, helpText, MENU } from "./commands.ts";
import { commandFor, handleRequest } from "./handler.ts";
import { makeKit, textMessage, webhook } from "./testkit.ts";

const NOW = new Date("2027-01-10T00:00:00Z");
const post = (kit: ReturnType<typeof makeKit>, update: unknown) => handleRequest(webhook(update), kit.deps);

function read(id: string, day: string, odds: number[][], received = `${day}T08:00:00Z`): RecordRead {
  return {
    intakeId: id,
    receivedAt: received,
    rows: odds.map((o, i) => ({ position: i + 1, home: `${id} H${i}`, away: `${id} A${i}`, kickoffAt: `${day}T12:00:00Z`, odds: o, fixtureId: `${id}-${i}` })),
  };
}

function results(r: RecordRead, outcomes: string): [string, string][] {
  const names: Record<string, string> = { H: "HOME_WIN", D: "DRAW", A: "AWAY_WIN" };
  return [...outcomes].flatMap((c, i) => c === "?" ? [] : [[r.rows[i].fixtureId!, names[c]] as [string, string]]);
}

// The same cases are checked against the Python scoring in tests/test_jackpot_record_parity.py.
Deno.test("scores match the shared cases", () => {
  for (const c of cases) {
    const r = read("x", "2026-12-26", c.odds);
    const [card] = scoreCards({ reads: [r], results: new Map(results(r, c.outcomes)), found: [] });
    for (const size of [13, 16, 17] as const) {
      assert.equal(card.sizes[size].right, c.right[String(size) as "13"], `${c.name} ${size}`);
      assert.deepEqual(favouriteRow(c.odds, size).map((p) => p.index).sort((a, b) => a - b), c.chosen[String(size) as "13"]);
    }
  }
});

Deno.test("only complete cards count, found results fill gaps and a screenshot wins over the web", () => {
  const even = Array.from({ length: 17 }, () => [1.5, 4, 6]);
  const full = read("a", "2026-12-26", even);
  const part = read("b", "2027-01-02", even);
  const early = read("c", "2026-12-19", even);
  const late = read("d", "2027-01-03", even, "2027-01-03T13:00:00Z");
  const data: RecordData = {
    reads: [full, part, early, late],
    results: new Map([...results(full, "HHHHHHHHHHHHHHHH?"), ...results(part, "HHH??????????????")]),
    found: [
      { intakeId: "a", position: 17, source: "web", outcome: "AWAY_WIN" },
      { intakeId: "a", position: 17, source: "screenshot", outcome: "HOME_WIN" },
    ],
  };
  const text = recordText(data, NOW);
  assert.match(text, /^Jackpot record: 1\/10 complete cards/);
  assert.match(text, /13 matches: best 13\/13, average 13\.0/);
  assert.match(text, /26 December: 13\/13, 16\/16, 17\/17/);
  assert.match(text, /2 January: 3 of 17 results known, not counted/);
  assert.doesNotMatch(text, /19 December|3 January/);
});

Deno.test("the same slate sent twice counts once, and no card says how to send one", () => {
  const odds = Array.from({ length: 17 }, () => [2, 3.2, 3.5]);
  const first = read("a", "2026-12-26", odds);
  const again = { ...first, intakeId: "a2", receivedAt: "2026-12-26T09:00:00Z" };
  assert.equal(scoreCards({ reads: [first, again], results: new Map(), found: [] }).length, 1);
  assert.match(recordText({ reads: [], results: new Map(), found: [] }, NOW), /No jackpot card to count yet/);
});

Deno.test("/record replies and is audited", async () => {
  const kit = makeKit();
  await post(kit, textMessage("/record"));
  assert.match(kit.tg.sent.at(-1)!.text, /No jackpot card to count yet/);
  assert.equal(kit.store.audits.at(-1)!.detail, "record");
  assert.ok(MENU.some((m) => m.command === "record"));
  assert.match(helpText(10), /- \/record:/);
});

for (const gone of ["scoreboard", "eli5", "today"]) {
  Deno.test(`/${gone} is gone from help, the menu and the routes`, async () => {
    assert.ok(!COMMANDS.some((c) => c.name === gone));
    assert.ok(!MENU.some((m) => m.command === gone));
    assert.doesNotMatch(helpText(10), new RegExp(`/${gone}|scoreboard`));
    assert.equal(commandFor({ text: `/${gone}` } as never).name, "unknown");
    const kit = makeKit();
    await post(kit, textMessage(`/${gone}`));
    assert.match(kit.tg.sent.at(-1)!.text, /Send \/help/);
  });
}
