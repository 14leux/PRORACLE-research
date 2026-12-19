// Tests for reading a SportPesa listing PDF from its text layer (pdf_text.ts). The PDFs here are built by the
// test itself in the way a browser writes them: a Flate-compressed content stream of text objects, each placed
// by a "cm" and shown with kerned TJ arrays. The real 50-fixture card that exposed the vision read's losses
// (intake fea7d9c5) was also checked row by row against an independent reader when this was written.

import assert from "node:assert/strict";
import { extractPdfLines, extractPdfText, parseSportpesaLines, readPdfFixtures } from "./pdf_text.ts";
import { handleRequest } from "./handler.ts";
import { fileMessage, fixture, makeKit, row, webhook } from "./testkit.ts";

const ctx = { today: "2026-11-26", utcOffsetMinutes: 180 };

async function deflate(data: Uint8Array): Promise<Uint8Array> {
  const stream = new Blob([data as BlobPart]).stream().pipeThrough(new CompressionStream("deflate"));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

const esc = (t: string) => t.replace(/\\/g, "\\\\").replace(/\(/g, "\\(").replace(/\)/g, "\\)");
/** One text object at height y: the text split into kerned pieces the way a browser writes it. */
function textObject(text: string, y: number): string {
  const pieces = [...text].map((ch) => `(${esc(ch)}) 0.1`).join(" ");
  return `q 1 0 0 -1 15 ${y} cm BT 12 0 0 -12 0 0 Tm /TT1 1 Tf [ ${pieces} ] TJ ET Q\n`;
}

async function buildPdf(objects: string[], opts: { compress?: boolean } = {}): Promise<Uint8Array> {
  const enc = new TextEncoder();
  const body = enc.encode(objects.join(""));
  const data = opts.compress === false ? body : await deflate(body);
  const filter = opts.compress === false ? "" : " /Filter /FlateDecode";
  const parts = [
    enc.encode("%PDF-1.3\n1 0 obj\n<< /Length " + data.length + filter + " >>\nstream\n"),
    data,
    enc.encode("\nendstream\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"),
  ];
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of parts) {
    out.set(p, at);
    at += p.length;
  }
  return out;
}

interface Spec {
  when: string; // "26/11/26 - 18:00"
  home: string;
  away: string;
  prices: string[]; // numbers as printed
  boosted?: boolean;
  wrapAway?: [string, string]; // the away name wrapped onto a second line
  count?: string;
}

/** A listing page: an intro that names SportPesa, then one block per spec, top to bottom. */
function listing(specs: Spec[]): string[] {
  const out: string[] = [textObject("SportPesa is your best betting platform", 1000), textObject("FOOTBALL BETTING ODDS", 980)];
  let y = 900;
  for (const s of specs) {
    out.push(textObject(s.when, y), textObject("| ID: 1234", y));
    if (s.boosted) out.push(textObject("BOOSTED ODDS", y));
    out.push(textObject(s.home, y - 30));
    if (s.wrapAway) {
      out.push(textObject(s.wrapAway[0], y - 52), textObject(s.wrapAway[1], y - 65));
    } else out.push(textObject(s.away, y - 52));
    out.push(textObject(s.count ?? "25", y - 40), textObject("X-UP", y - 90));
    for (const p of s.prices) out.push(textObject(p, y - 140));
    y -= 200;
  }
  // the words HOME, DRAW and AWAY are drawn apart from their numbers, after everything else
  out.push(textObject("1X2", 10), textObject("HOME", 10), textObject("DRAW", 10), textObject("AWAY", 10));
  out.push(textObject("You have not selected any bet", 0));
  return out;
}

const SPECS: Spec[] = [
  { when: "26/11/26 - 18:00", home: "MANCHESTER CITY", away: "HULL CITY", prices: ["6.88", "11.47"], boosted: true },
  { when: "26/11/26 - 20:30", home: "LIVERPOOL", away: "TOTTENHAM", prices: ["1.88", "4.00", "3.85"] },
  { when: "26/11/26 - 14:00", home: "PERTH GLORY W", away: "x", wrapAway: ["WS WANDERERS", "W"], prices: ["3.90", "3.60", "1.90"] },
  { when: "26/11/26 - 14:30", home: "SEPSI OSK", away: "x", wrapAway: ["FK CSIKSZEREDA MIERCUREA", "CIUC"], prices: ["1.73", "3.50", "4.10"] },
];

Deno.test("the text layer of a compressed browser PDF comes back line by line with each line's height", async () => {
  const pdf = await buildPdf(listing(SPECS));
  const lines = (await extractPdfLines(pdf))!;
  assert.equal(lines[0].text, "SportPesa is your best betting platform");
  assert.equal(lines[0].y, 1000);
  const text = (await extractPdfText(pdf))!;
  assert.match(text, /MANCHESTER CITY\nHULL CITY\n25\nX-UP\n6\.88\n11\.47/);
  // an uncompressed content stream reads the same
  assert.equal(await extractPdfText(await buildPdf(listing(SPECS), { compress: false })), text);
});

Deno.test("escaped brackets, octal and accented bytes in a string are decoded", async () => {
  const content = "q 1 0 0 -1 0 50 cm BT /F 1 Tf [ (A\\(B\\)\\\\C \\216\\212) ] TJ ET Q\nq 1 0 0 -1 0 40 cm BT <4142> Tj ET Q\n";
  const text = (await extractPdfText(await buildPdf([content])))!;
  assert.equal(text, "A(B)\\C \u00e9\u00e4\nAB");
});

Deno.test("every block is read: names, kickoff in the printed zone, and prices in the order printed", async () => {
  const lines = (await extractPdfLines(await buildPdf(listing(SPECS))))!;
  const raw = parseSportpesaLines(lines)!;
  assert.equal(raw.fixtures.length, 4);
  const names = raw.fixtures.map((f) => `${f.home_team} v ${f.away_team}`);
  assert.deepEqual(names, [
    "MANCHESTER CITY v HULL CITY",
    "LIVERPOOL v TOTTENHAM",
    "PERTH GLORY W v WS WANDERERS W", // the tail "W" sits on the same line as its name
    "SEPSI OSK v FK CSIKSZEREDA MIERCUREA CIUC", // the tail wraps to a line a little below
  ]);
  const parsed = (await readPdfFixtures(await buildPdf(listing(SPECS)), ctx))!;
  assert.equal(parsed.bookmaker, "SportPesa");
  assert.equal(parsed.rows.length, 4);
  // 18:00 at +03:00 is 15:00 UTC
  assert.equal(parsed.rows[0].kickoff_at, "2026-11-26T15:00:00.000Z");
  // a boosted block prints only draw and away: no full 1X2, so no prices (same rule as the vision read)
  assert.deepEqual([parsed.rows[0].home_odds, parsed.rows[0].draw_odds, parsed.rows[0].away_odds], [null, null, null]);
  assert.deepEqual([parsed.rows[1].home_odds, parsed.rows[1].draw_odds, parsed.rows[1].away_odds], [1.88, 4, 3.85]);
  assert.equal(parsed.rows[1].kickoff_at, "2026-11-26T17:30:00.000Z");
});

Deno.test("anything not fully understood returns null, so the vision read takes over", async () => {
  // not a PDF, or a PDF with no text
  assert.equal(await readPdfFixtures(new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8, 9]), ctx), null);
  assert.equal(await readPdfFixtures(await buildPdf(["0 0 1 1 re f\n"]), ctx), null);
  // text that is not a SportPesa listing
  const other = await buildPdf(["q 1 0 0 -1 0 50 cm BT /F 1 Tf [ (Some other site) ] TJ ET Q\n"]);
  assert.equal(await readPdfFixtures(other, ctx), null);
  // a block with three name lines of equal spacing (cannot tell which team wrapped): the whole file is refused
  const three = listing(SPECS.slice(0, 2));
  three.splice(7, 0, textObject("EXTRA NAME", 900 - 41));
  assert.equal(await readPdfFixtures(await buildPdf(three), ctx), null);
  // a price that is not a price
  const bad = listing([{ ...SPECS[1], prices: ["1.88", "4.00", "3.85", "9.99"] }, SPECS[1], SPECS[1]]);
  assert.equal(await readPdfFixtures(await buildPdf(bad), ctx), null);
  // a year far from today: the kickoff cannot be read, so nothing is used
  const old = listing(SPECS.slice(0, 3).map((s) => ({ ...s, when: s.when.replace("/26 ", "/99 ") })));
  assert.equal(await readPdfFixtures(await buildPdf(old), ctx), null);
});

Deno.test("a damaged or hostile file cannot make the reader throw or hang", async () => {
  const good = await buildPdf(listing(SPECS));
  const cut = good.subarray(0, Math.floor(good.length / 2));
  assert.equal(await readPdfFixtures(cut, ctx), null);
  const junk = new TextEncoder().encode("%PDF-1.4\n<< /Length 10 /Filter /FlateDecode >>\nstream\n\u0000\u0001garbage\nendstream\n");
  assert.equal(await readPdfFixtures(junk, ctx), null);
});

// --- through the handler ------------------------------------------------------------------------

Deno.test("a PDF listing is read from its text: no vision call, no tokens, every row kept", async () => {
  const kit = makeKit();
  const specs: Spec[] = [
    { when: "26/11/26 - 18:00", home: "Alpha", away: "Beta", prices: ["1.50", "4.00", "6.00"] },
    { when: "26/11/26 - 19:00", home: "Gamma", away: "Delta", prices: ["2.10", "3.30", "3.40"] },
    { when: "26/11/26 - 20:00", home: "Eps", away: "Zeta", prices: ["2.50", "3.20", "2.90"] },
  ];
  kit.tg.files.set("doc-1", await buildPdf(listing(specs)));
  kit.store.fixtures = [
    fixture("f1", "Alpha", "Beta", "2026-11-26T15:00:00Z"),
    fixture("f2", "Gamma", "Delta", "2026-11-26T16:00:00Z"),
    fixture("f3", "Eps", "Zeta", "2026-11-26T17:00:00Z"),
  ];
  await handleRequest(webhook(fileMessage({ mime: "application/pdf" })), kit.deps);
  assert.equal(kit.visionCalls.length, 0, "the vision model was not called");
  const intake = kit.store.intakes[0];
  assert.equal(intake.rows.length, 3);
  assert.deepEqual(intake.rows.map((r) => r.fixtureId), ["f1", "f2", "f3"]);
  assert.equal(intake.ticket.inputTokens, null);
  assert.equal(intake.ticket.model, "pdf-text");
  assert.match(kit.store.audits.find((a) => a.action === "TICKET")!.detail ?? "", /via=pdf-text/);
});

Deno.test("a PDF the text reader does not understand still goes to the vision read", async () => {
  const kit = makeKit();
  kit.tg.files.set("doc-1", await buildPdf(["q 1 0 0 -1 0 50 cm BT /F 1 Tf [ (Some other site) ] TJ ET Q\n"]));
  kit.setVision({ fixtures: [row("Alpha", "Beta")] });
  kit.store.fixtures = [fixture("f1", "Alpha", "Beta", "2026-11-26T12:00:00Z")];
  await handleRequest(webhook(fileMessage({ mime: "application/pdf" })), kit.deps);
  assert.equal(kit.visionCalls.length, 1);
  assert.equal(kit.store.intakes[0].ticket.model, kit.deps.model);
});
