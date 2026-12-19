// Reads a betting-site PDF from its own text layer, without the vision model. A PDF made by a browser's
// "print to PDF" carries the page's real text: every name, kickoff time and price exactly as printed. Reading
// that is exact, free and has no row limit, while a vision read of the same page once dropped 16 of 50
// rows and mixed up kickoff times (intake fea7d9c5, 2026-12-19).
//
// Everything here is all-or-nothing: if the file has no usable text layer, is not a listing in the one layout
// understood (SportPesa's), or any block of it cannot be read cleanly, the answer is null and the handler
// falls back to the vision read as before. A partial text read is never used.
//
// No imports from outside this folder: the CI runs with --no-remote, and a PDF parser from npm would be one
// more dependency in code that reads files strangers can send. The extractor below handles what a browser
// writes (Flate-compressed content streams, single-byte fonts); anything else returns null.

import { parseVisionOutput, type ParsedTicket } from "./vision.ts";

const MAX_PDF_BYTES = 20 * 1024 * 1024;
const MAX_STREAMS = 400;
const MAX_INFLATED_BYTES = 24 * 1024 * 1024;

// Bytes 0x80..0xFF of MacRoman, the encoding a browser PDF declares for its simple fonts.
const MAC_ROMAN_HIGH =
  "ÄÅÇÉÑÖÜáàâäãåçéèêëíìîïñóòôöõúùûü†°¢£§•¶ß®©™´¨≠ÆØ∞±≤≥¥µ∂∑∏π∫ªºΩæø¿¡¬√ƒ≈∆«»…\u00a0ÀÃÕŒœ–—“”‘’÷◊ÿŸ⁄€‹›ﬁﬂ‡·‚„‰ÂÊÁËÈÍÎÏÌÓÔ\uf8ffÒÚÛÙıˆ˜¯˘˙˚¸˝˛ˇ";

export function macRomanChar(byte: number): string {
  return byte < 0x80 ? String.fromCharCode(byte) : MAC_ROMAN_HIGH[byte - 0x80] ?? "";
}

async function inflate(data: Uint8Array): Promise<Uint8Array | null> {
  try {
    const stream = new Blob([data as BlobPart]).stream().pipeThrough(new DecompressionStream("deflate"));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  } catch {
    return null;
  }
}

const latin1 = new TextDecoder("latin1");

/** The text of every page's text-showing operators, one line per text object, in file order. Null when none. */
export interface PdfLine {
  text: string;
  /** The vertical place of its text object on the page, when the file gives one (0 otherwise). */
  y: number;
}

export async function extractPdfText(bytes: Uint8Array): Promise<string | null> {
  const lines = await extractPdfLines(bytes);
  return lines === null ? null : lines.map((l) => l.text).join("\n");
}

/** As `extractPdfText`, with each line's vertical place. */
export async function extractPdfLines(bytes: Uint8Array): Promise<PdfLine[] | null> {
  if (bytes.length < 8 || bytes.length > MAX_PDF_BYTES) return null;
  const head = latin1.decode(bytes.subarray(0, 8));
  if (!head.startsWith("%PDF-")) return null;
  const raw = latin1.decode(bytes);
  const lines: PdfLine[] = [];
  let inflated = 0;
  let streams = 0;
  let from = 0;
  while (streams < MAX_STREAMS) {
    const s = raw.indexOf("stream", from);
    if (s < 0) break;
    from = s + 6;
    if (raw.startsWith("endstream", s - 3) || raw[s - 1] === "d") continue; // the end of a stream, not its start
    let start = s + 6;
    if (raw[start] === "\r") start++;
    if (raw[start] === "\n") start++;
    const end = raw.indexOf("endstream", start);
    if (end < 0) break;
    from = end + 9;
    streams++;
    const dictStart = raw.lastIndexOf("<<", s);
    const dict = dictStart >= 0 && s - dictStart < 2000 ? raw.slice(dictStart, s) : "";
    if (/\/Subtype\s*\/Image/.test(dict) || /\/Type\s*\/XRef/.test(dict) || /\/Type\s*\/ObjStm/.test(dict)) continue;
    // The declared /Length is exact when it is a plain number; otherwise drop the line break before "endstream".
    const declared = dict.match(/\/Length\s+(\d+)(?!\s+\d+\s+R)/);
    let stop = end;
    if (declared !== null && start + Number(declared[1]) <= end) stop = start + Number(declared[1]);
    else if (raw[stop - 1] === "\n") stop -= raw[stop - 2] === "\r" ? 2 : 1;
    else if (raw[stop - 1] === "\r") stop -= 1;
    let body = bytes.subarray(start, stop);
    if (/\/FlateDecode/.test(dict)) {
      const out = await inflate(body);
      if (out === null) continue;
      inflated += out.length;
      if (inflated > MAX_INFLATED_BYTES) return null;
      body = out;
    } else if (/\/Filter/.test(dict)) {
      continue; // some other encoding: not understood
    }
    const content = latin1.decode(body);
    if (!/\bBT\b/.test(content) || !/(?:TJ|Tj)\b/.test(content)) continue;
    lines.push(...textLines(content));
  }
  const out = lines.map((l) => ({ text: l.text.replace(/\s+/g, " ").trim(), y: l.y })).filter((l) => l.text !== "");
  return out.length === 0 ? null : out;
}

const WS = new Set([" ", "\n", "\r", "\t", "\f", "\0"]);
const DELIM = new Set(["(", ")", "<", ">", "[", "]", "{", "}", "/", "%"]);

/** One string per text object (BT..ET), and a break at every move to a new line inside one. */
function textLines(content: string): PdfLine[] {
  const lines: PdfLine[] = [];
  let y = 0; // the page height of the last "cm" (a browser PDF sets each text object's place that way)
  let numbers: number[] = [];
  let line = "";
  let shown = false;
  const flush = () => {
    if (line !== "") lines.push({ text: line, y });
    line = "";
    shown = false;
  };
  let i = 0;
  const n = content.length;
  let pending: string[] = []; // strings seen since the last operator
  while (i < n) {
    const ch = content[i];
    if (WS.has(ch)) {
      i++;
    } else if (ch === "%") {
      while (i < n && content[i] !== "\n" && content[i] !== "\r") i++;
    } else if (ch === "(") {
      const [text, next] = readLiteral(content, i);
      pending.push(text);
      i = next;
    } else if (ch === "<" && content[i + 1] === "<") {
      i += 2; // an inline dictionary: skip its marker, the keys are ignored as words
    } else if (ch === "<") {
      const close = content.indexOf(">", i);
      if (close < 0) break;
      const hex = content.slice(i + 1, close).replace(/\s+/g, "");
      let text = "";
      for (let k = 0; k + 1 < hex.length + 1; k += 2) {
        const pair = hex.slice(k, k + 2).padEnd(2, "0");
        text += macRomanChar(parseInt(pair, 16));
      }
      pending.push(text);
      i = close + 1;
    } else if (ch === ">" || ch === "[" || ch === "]" || ch === ")" || ch === "{" || ch === "}") {
      i++;
    } else if (ch === "/") {
      i++;
      while (i < n && !WS.has(content[i]) && !DELIM.has(content[i])) i++;
    } else {
      let j = i;
      while (j < n && !WS.has(content[j]) && !DELIM.has(content[j])) j++;
      const word = content.slice(i, j);
      i = j === i ? i + 1 : j;
      switch (word) {
        case "BT":
          flush();
          pending = [];
          break;
        case "ET":
          flush();
          pending = [];
          break;
        case "Tj":
        case "TJ":
        case "'":
        case '"':
          if (word === "'" || word === '"') {
            if (shown) flush();
          }
          line += pending.join("");
          shown = true;
          pending = [];
          break;
        case "cm":
          if (numbers.length >= 6) y = numbers[numbers.length - 1];
          numbers = [];
          pending = [];
          break;
        case "Td":
        case "TD":
        case "T*":
        case "Tm":
          if (shown) flush();
          pending = [];
          break;
        case "BI": {
          const end = content.indexOf("EI", i);
          i = end < 0 ? n : end + 2;
          pending = [];
          break;
        }
        default:
          if (/^[+-]?[\d.]+$/.test(word)) numbers.push(Number(word));
          else {
            pending = [];
            numbers = [];
          }
      }
    }
  }
  flush();
  return lines;
}

function readLiteral(content: string, start: number): [string, number] {
  let depth = 0;
  let out = "";
  let i = start;
  while (i < content.length) {
    const ch = content[i];
    if (ch === "\\") {
      const next = content[i + 1];
      i += 2;
      if (next === "n") out += "\n";
      else if (next === "r") out += "\r";
      else if (next === "t") out += "\t";
      else if (next === "b") out += "\b";
      else if (next === "f") out += "\f";
      else if (next === "\r") {
        if (content[i] === "\n") i++;
      } else if (next === "\n") {
        // a line continuation
      } else if (next >= "0" && next <= "7") {
        let digits = next;
        while (digits.length < 3 && content[i] >= "0" && content[i] <= "7") digits += content[i++];
        out += macRomanChar(parseInt(digits, 8) & 0xff);
      } else out += next;
      continue;
    }
    if (ch === "(") {
      depth++;
      if (depth > 1) out += ch;
    } else if (ch === ")") {
      depth--;
      if (depth === 0) return [out, i + 1];
      out += ch;
    } else {
      out += ch === undefined ? "" : macRomanChar(ch.charCodeAt(0) & 0xff);
    }
    i++;
  }
  return [out, content.length];
}

// --- the SportPesa football listing -------------------------------------------------------------

// The date and time start a block; the "| ID: n" tag may sit on the same line or on the next one.
const HEADER = /^(\d{2})\/(\d{2})\/(\d{2}) - (\d{2}):(\d{2})\b/;
// Lines of one name are closer than this many points; two names are further apart.
const WRAP_GAP = 17;
const MARKERS = new Set(["1X2", "X-UP", "X", "HOME", "DRAW", "AWAY", "BOOSTED", "ODDS"]);

interface Block {
  home: string;
  away: string;
  date: string;
  time: string;
  prices: { home: number | null; draw: number | null; away: number | null };
}

/**
 * The three prices of one block, in the order printed: home, draw, away. The words HOME, DRAW and AWAY are drawn
 * apart from their numbers in this layout, so only the order of the numbers is used. A block with exactly three
 * prices is a full 1X2; a boosted block prints only draw and away (two numbers) and, like the vision read, a
 * block without all three prices gets none.
 */
function priceTokens(tokens: string[]): Block["prices"] | null {
  const numbers: number[] = [];
  for (const t of tokens) {
    if (/^\d+\.\d+$/.test(t)) numbers.push(Number(t));
    else if (/^\d{1,3}$/.test(t) || MARKERS.has(t)) continue; // a market count, or a heading
    else break; // the footer: the prices have ended
  }
  if (numbers.length === 3) return { home: numbers[0], draw: numbers[1], away: numbers[2] };
  if (numbers.length <= 2) return { home: null, draw: null, away: null };
  return null; // more than three: not understood
}

/**
 * The fixtures of a SportPesa football listing, from the text `extractPdfText` returns. Null unless every block
 * of the text reads cleanly: two team names, a kickoff, and prices in a layout understood.
 */
export function parseSportpesaLines(all: readonly PdfLine[]): { bookmaker: string; fixtures: Record<string, unknown>[] } | null {
  if (!/sportpesa/i.test(all.map((l) => l.text).join("\n"))) return null;
  const lines = all.map((l) => l.text.trim()).filter((l) => l !== "");
  const ys = all.filter((l) => l.text.trim() !== "").map((l) => l.y);
  const starts: number[] = [];
  lines.forEach((l, i) => {
    if (HEADER.test(l)) starts.push(i);
  });
  if (starts.length < 3) return null;
  const blocks: Block[] = [];
  for (let b = 0; b < starts.length; b++) {
    const header = lines[starts[b]].match(HEADER)!;
    const first = starts[b] + 1;
    const last = b + 1 < starts.length ? starts[b + 1] : lines.length;
    const keep: number[] = [];
    for (let k = first; k < last; k++) if (!/^\|?\s*ID:\s*\d+$/.test(lines[k])) keep.push(k);
    const body = keep.map((k) => lines[k]);
    const bodyY = keep.map((k) => ys[k]);
    const teams: string[] = [];
    let lastY = 0;
    let cut = body.length;
    for (let k = 0; k < body.length; k++) {
      const l = body[k];
      if (/^\d{1,3}$/.test(l) || /^BOOSTED ODDS$/i.test(l)) continue; // a market count, a tag
      const first = l.split(" ")[0];
      if (MARKERS.has(first) || /^\d+\.\d+$/.test(first)) {
        cut = k;
        break;
      }
      // A long name wraps onto a second line a little below the first (13 points; two names are 22 apart), or its
      // tail sits on the same line as a separate text object ("WS WANDERERS" then "W"). Both join the name before.
      const gap = teams.length > 0 ? lastY - bodyY[k] : Infinity;
      if (teams.length > 0 && gap < WRAP_GAP) teams[teams.length - 1] += ` ${l}`;
      else teams.push(l);
      lastY = bodyY[k];
    }
    if (teams.length !== 2) { return null; }
    const home = teams[0];
    // The market count prints on the same line as the away team when it is short: "COVENTRY 25".
    const away = teams[1].replace(/\s[1-9]\d$/, "");
    if (home === "" || away === "" || /\d{2}\/\d{2}\/\d{2}/.test(home + away)) return null;
    const prices = priceTokens(body.slice(cut).join(" ").split(" ").filter((t) => t !== ""));
    if (prices === null) return null;
    const yy = Number(header[3]);
    blocks.push({
      home,
      away,
      date: `20${String(yy).padStart(2, "0")}-${header[2]}-${header[1]}`,
      time: `${header[4]}:${header[5]}`,
      prices,
    });
  }
  return {
    bookmaker: "SportPesa",
    fixtures: blocks.map((b) => ({
      home_team: b.home,
      away_team: b.away,
      kickoff_date: b.date,
      kickoff_time: b.time,
      home_odds: b.prices.home,
      draw_odds: b.prices.draw,
      away_odds: b.prices.away,
    })),
  };
}

/**
 * Tries the text layer of a PDF. Returns the same shape a vision read produces, or null when the file is not a
 * listing this reader fully understands (the caller then uses the vision read).
 */
export async function readPdfFixtures(
  bytes: Uint8Array,
  ctx: { today: string; utcOffsetMinutes: number },
): Promise<ParsedTicket | null> {
  const lines = await extractPdfLines(bytes);
  if (lines === null) return null;
  const raw = parseSportpesaLines(lines);
  if (raw === null) return null;
  const parsed = parseVisionOutput(raw, ctx);
  // Every block must have become a row: a name, a time or a price that did not validate means this reader
  // does not understand the file, so none of it is used.
  if (parsed.rejected.length > 0 || parsed.rows.length !== raw.fixtures.length) return null;
  if (parsed.rows.some((r) => r.kickoff_at === null)) return null;
  return parsed;
}
