// Terminal escape codes in logs. The basic SGR styles (16 colours, bold, dim, italic, underline,
// reset) become CSS classes (runs.css: .act-ansi-*; never inline styles, for the CSP), every other
// escape sequence is dropped, and search, Copy log and find work on the text without them.
// Styles end at each line's end, so every line renders the same alone (long logs render only the
// lines in view) as in the whole text.

const ESC = "\x1b";

/**
 * One escape sequence: CSI (ESC [ params intermediates final; group 1 the params, group 2 the
 * final byte), OSC (ESC ] ... BEL or ESC \), a character set (ESC ( B) or another two-byte one; or
 * a lone ESC that starts none of these.
 */
const SEQUENCE = /\x1b(?:\[([0-?]*)[ -/]*([@-~])|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()*+][ -~]|[@-Z\\-_a-z0-9=<>])?/g;

/** A sequence cut off at the end of a piece of text that more text may finish. */
const UNFINISHED = /\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?|[()*+])?$/;

export function hasEscapes(text: string): boolean {
  return text.includes(ESC);
}

/** The text without escape sequences. */
export function stripAnsi(text: string): string {
  return hasEscapes(text) ? text.replace(SEQUENCE, "") : text;
}

/** SGR state: colours 0-15 or -1 for the default, and flags. */
interface Style {
  fg: number;
  bg: number;
  bold: boolean;
  dim: boolean;
  italic: boolean;
  underline: boolean;
}

const PLAIN: Style = { fg: -1, bg: -1, bold: false, dim: false, italic: false, underline: false };

/** A colour 0-15 from a 256-colour index (the first 16 are the basic ones), else -1 (not shown). */
const basic = (n: number | undefined) => (n !== undefined && n >= 0 && n < 16 ? n : -1);

function setColour(style: Style, code: number, colour: number): void {
  if (colour < 0) return;
  if (code === 38) style.fg = colour;
  else if (code === 48) style.bg = colour;
  // 58 is the underline's colour: not shown.
}

function applySgr(style: Style, params: string): Style {
  const next = { ...style };
  if (params === "") return { ...PLAIN };
  const parts = params.split(";");
  const num = (p: string | undefined) => (p === undefined ? undefined : p === "" ? 0 : Number(p));
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i]!;
    if (part.includes(":")) {
      // ITU sub-parameters, one parameter: 38:5:n, 38:2:[space]:r:g:b, 4:3 (curly underline).
      const sub = part.split(":").map(num);
      const c = sub[0];
      if (c === 38 || c === 48 || c === 58) {
        if (sub[1] === 5) setColour(next, c, basic(sub[2]));
      } else if (c === 4) next.underline = sub[1] !== 0;
      continue;
    }
    const c = num(part)!;
    if (c === 0) Object.assign(next, PLAIN);
    else if (c === 1) next.bold = true;
    else if (c === 2) next.dim = true;
    else if (c === 3) next.italic = true;
    else if (c === 4) next.underline = true;
    else if (c === 22) next.bold = next.dim = false;
    else if (c === 23) next.italic = false;
    else if (c === 24) next.underline = false;
    else if (c >= 30 && c <= 37) next.fg = c - 30;
    else if (c === 39) next.fg = -1;
    else if (c >= 40 && c <= 47) next.bg = c - 40;
    else if (c === 49) next.bg = -1;
    else if (c >= 90 && c <= 97) next.fg = c - 90 + 8;
    else if (c >= 100 && c <= 107) next.bg = c - 100 + 8;
    else if (c === 38 || c === 48 || c === 58) {
      // 38;5;n (256 colours) or 38;2;r;g;b (true colour, not shown); 58 the same for underlines.
      const mode = num(parts[i + 1]);
      if (mode === 5) {
        setColour(next, c, basic(num(parts[i + 2])));
        i += 2;
      } else if (mode === 2) i += 4;
      else i = parts.length;
    }
  }
  return next;
}

function classOf(style: Style): string {
  let cls = "";
  if (style.fg >= 0) cls += ` act-ansi-f${style.fg}`;
  if (style.bg >= 0) cls += ` act-ansi-g${style.bg}`;
  if (style.bold) cls += " act-ansi-b";
  if (style.dim) cls += " act-ansi-d";
  if (style.italic) cls += " act-ansi-i";
  if (style.underline) cls += " act-ansi-u";
  return cls.slice(1);
}

/** A run of text in one style ("" for none). */
export interface Segment {
  text: string;
  cls: string;
}

/**
 * The text as segments of one style each, without escape sequences. Styles reset at each "\n".
 * Adjacent segments always differ in style; empty ones are left out.
 */
export function ansiSegments(text: string): Segment[] {
  if (!hasEscapes(text)) return text === "" ? [] : [{ text, cls: "" }];
  return parse(text, PLAIN).segments;
}

function parse(text: string, start: Style): { segments: Segment[]; end: Style } {
  const out: Segment[] = [];
  let style = start;
  let cls = classOf(style);
  const add = (piece: string, c: string) => {
    if (piece === "") return;
    const last = out[out.length - 1];
    if (last && last.cls === c) last.text += piece;
    else out.push({ text: piece, cls: c });
  };
  const push = (piece: string) => {
    // A style ends at the line's end.
    const nl = cls === "" ? -1 : piece.indexOf("\n");
    if (nl === -1) return add(piece, cls);
    add(piece.slice(0, nl), cls);
    style = PLAIN;
    cls = "";
    add(piece.slice(nl), "");
  };
  let at = 0;
  SEQUENCE.lastIndex = 0;
  for (let m = SEQUENCE.exec(text); m !== null; m = SEQUENCE.exec(text)) {
    push(text.slice(at, m.index));
    at = m.index + m[0].length;
    if (m[2] === "m") {
      style = applySgr(style, m[1]!);
      cls = classOf(style);
    }
  }
  push(text.slice(at));
  return { segments: out, end: style };
}

/**
 * Pieces of a text that arrives a piece at a time, each as its own segments: a sequence cut off at
 * a piece's end moves to the next piece, and a style carries over within a line. Earlier pieces
 * give the same segments whatever comes after them.
 */
export function pieceSegments(pieces: readonly string[]): Segment[][] {
  const out: Segment[][] = [];
  let carry = "";
  let style = PLAIN;
  for (let p = 0; p < pieces.length; p++) {
    let piece = carry + pieces[p]!;
    carry = "";
    if (p < pieces.length - 1) {
      const cut = UNFINISHED.exec(piece);
      if (cut && cut[0] !== "") {
        carry = cut[0];
        piece = piece.slice(0, cut.index);
      }
    }
    if (style === PLAIN && !hasEscapes(piece)) {
      out.push(piece === "" ? [] : [{ text: piece, cls: "" }]);
      continue;
    }
    const parsed = parse(piece, style);
    out.push(parsed.segments);
    style = parsed.end;
  }
  return out;
}

/** Text with the find term's matches marked: segments cut where a match starts or ends. */
export function markSegments(segments: readonly Segment[], ranges: readonly [number, number][]): { text: string; cls: string; hit: boolean }[] {
  const out: { text: string; cls: string; hit: boolean }[] = [];
  let pos = 0;
  let r = 0;
  for (const seg of segments) {
    let i = 0;
    while (i < seg.text.length) {
      const abs = pos + i;
      while (r < ranges.length && ranges[r]![1] <= abs) r++;
      const range = ranges[r];
      let end: number;
      let hit = false;
      if (range && range[0] <= abs) {
        hit = true;
        end = Math.min(seg.text.length, range[1] - pos);
      } else {
        end = range ? Math.min(seg.text.length, range[0] - pos) : seg.text.length;
      }
      out.push({ text: seg.text.slice(i, end), cls: seg.cls, hit });
      i = end;
    }
    pos += seg.text.length;
  }
  return out;
}
