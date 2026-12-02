// Shared report score parsing for the model, writers and audits.
// Field names drifted across ~400 reports. Accept the observed variants rather than
// treating a rename as missing data: `comp_score` and `score` alone accounted for dozens
// of reports being written off as unparseable.
const ALIASES = {
  match_w_cv: ['match_w_cv', 'match'],
  north_star: ['north_star', 'northstar', 'north star'],
  comp: ['comp_score', 'comp'],
  cultural_signals: ['cultural_signals', 'cultural', 'culture'],
  red_flags_adj: ['red_flags_adj', 'red_flags', 'red flags'],
  global: ['global', 'global_score', 'score'],
};
const FIELDS = Object.keys(ALIASES);
export const DIMS = ['match_w_cv', 'north_star', 'comp', 'cultural_signals'];

// Dimensions decide first: a parse missing a dimension cannot compute a base at all, so
// three dimensions plus `global` must never outrank four without it. Among parses with
// the SAME dimension count, one that also carries `global` wins, since the audit compares
// the stated global with the recomputed one. Before that tie-break, a CRLF report's YAML
// block failed to match (see below), the markdown table tied on four dimensions, was
// pushed first, and won.
const completeness = (c) =>
  2 * DIMS.filter((k) => c && c[k] !== null && c[k] !== undefined).length
  + (c && c.global !== null && c.global !== undefined ? 1 : 0);

/**
 * Reports use several shapes for the score block. Rather than committing to whichever
 * shape matches first, extract a candidate from EVERY shape and keep the most complete.
 * The old precedence-based version silently returned a half-filled YAML match and never
 * fell through to a perfectly good table further down the same file.
 */
export function parseScores(text) {
  // A typographic minus (U+2212) is a minus. Hand-written June reports spell penalties
  // "−1.0" in their tables, and `-?[\d.]+` read that as no number at all, so the penalty
  // vanished whenever the table was the parse that won (2026-11-17: one report recorded
  // 4.70 with a stated -1.0 dropped; 15 reports carry the spelling).
  text = String(text ?? '').replace(/\u2212/g, '-')
    // An en or em dash before a digit is a minus too: "red flags \u20130.4" read as +0.4 and
    // raised base by 0.8 (Codex review, 2026-11-17). Folding the dash inside a range
    // ("2.5\u20133.0") is harmless, since every shape reads the FIRST number either way.
    .replace(/[\u2013\u2014][ \t]?(?=\d)/g, '-');
  const num = (s) => { const v = parseFloat(s); return Number.isFinite(v) ? v : null; };
  // A value outside its scale is not a score, it is some other number the pattern caught:
  // the prose shape read "comp (clears $250K" as comp 250 on several reports and "match 25"
  // on one (2026-11-17), which made that candidate look complete, outrank nothing better,
  // and push base above 5, so apply-model skipped the report and its row was never
  // modelled. Dropping the value lets a real block win, or the report read as unscored.
  const inScale = (f, v) => v === null || v === undefined
    || (f === 'red_flags_adj' ? Math.abs(v) <= 5 : v >= 0 && v <= 5);
  const pick = (form, get) => {
    const o = { form };
    for (const f of FIELDS) {
      let v = null;
      for (const a of ALIASES[f]) { v = get(a); if (v !== null && v !== undefined && inScale(f, v)) break; v = null; }
      o[f] = v ?? null;
    }
    return o;
  };
  const candidates = [];

  // 1. YAML block:  scores:\n  match_w_cv: 4.2
  // Trailing `# comment` must be tolerated: the provenance markers written by the
  // re-derivation passes carry one, and a stricter pattern terminated the block early
  // and silently dropped every field below the first annotated line.
  // Line endings are `\r?\n`: 307 of 1389 reports on disk are CRLF (2026-11-08), and a
  // bare `\n` here made every one of them read as having no machine score block.
  for (const m of text.matchAll(/scores:[ \t]*\r?\n((?:[ \t]*[\w ]+:\s*-?[\d.]+[ \t]*(?:#[^\r\n]*)?\r?\n)+)/g)) {
    const b = m[1];
    candidates.push(pick('yaml', (k) => {
      const x = b.match(new RegExp(`^[ \\t]*${k}:\\s*(-?[\\d.]+)`, 'im')); return x ? num(x[1]) : null;
    }));
  }

  // 2. Inline dict:  scores: {match_w_cv: 3.3, ...}
  for (const m of text.matchAll(/scores:\s*\{([^}]*)\}/g)) {
    const b = m[1];
    candidates.push(pick('inline', (k) => {
      // Whole keys only: `score` matched the tail of `comp_score` (Codex review, 2026-11-17).
      const x = b.match(new RegExp(`(?<![\\w])['"]?${k}['"]?\\s*:\\s*(-?[\\d.]+)`, 'i')); return x ? num(x[1]) : null;
    }));
  }

  // 3. Markdown table:  | match_w_cv | 4.2 |
  candidates.push(pick('table', (k) => {
    // The label must END the key: `| comp_basis | 3 |` was read as comp 3. A trailing
    // qualifier such as "comp (vs tech-art range)" still matches (Codex review, 2026-11-17).
    const x = text.match(new RegExp(`\\|\\s*\\**${k}(?![\\w])\\**[^|]*\\|\\s*\\**\\s*(-?[\\d.]+)`, 'i')); return x ? num(x[1]) : null;
  }));

  // 4. Loose key/value anywhere:  match_w_cv: 4.2   (outside any scores: block)
  candidates.push(pick('loose', (k) => {
    const x = text.match(new RegExp(`^[ \\t]*${k}:\\s*(-?[\\d.]+)`, 'im')); return x ? num(x[1]) : null;
  }));

  // 5. Prose run:  match 4.2 · North Star 4.6 · comp 4.6 · cultural 4.7 · red flags -0.3
  candidates.push(pick('prose', (k) => {
    const x = text.match(new RegExp(`\\b${k}\\b[^\\d\\n-]{0,12}(-?[\\d.]+)`, 'i')); return x ? num(x[1]) : null;
  }));

  candidates.sort((a, b) => completeness(b) - completeness(a));
  return candidates[0] || null;
}

export { computeBase as computeGlobal } from './score-model.mjs';

