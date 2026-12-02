#!/usr/bin/env node
/**
 * apply-model.mjs — apply the adopted scoring model to the tracker and reports.
 *
 * Adopted 2026-07-27, wiring five separately-tuned models into one pass. They
 * multiply, so applying them one at a time gives a different board than applying
 * them together; this is the single place that composes them.
 *
 *   base  = weightedMean(match_w_cv, north_star, comp, cultural_signals) + red_flags_adj
 *   final = min(5, base * compFactor * prefFactor * arrFactor) * min(1, match_w_cv / FIT_NEUTRAL)
 *
 * See score-model.mjs for what each factor is and why.
 *
 * Provenance: the pre-model score is preserved as `global_premodel` in each
 * report's score block, and the factors are written alongside it, so any row can
 * be traced back and the pass is re-runnable rather than one-way.
 *
 * Usage:
 *   node apply-model.mjs              # dry run, prints what would change
 *   node apply-model.mjs --apply      # rewrite data/applications.md
 *   node apply-model.mjs --apply --reports   # also annotate reports/
 */
import { readFileSync, writeFileSync, existsSync, copyFileSync } from 'fs';
import { join } from 'path';
import { createHash } from 'node:crypto';
import { columnsOf, reportFileOf, setCell, trackerRows } from './tracker-rows.mjs';
import { guardArgs } from './cli-guard.mjs';

const args = guardArgs({
  name: 'apply-model.mjs',
  summary: 'apply the adopted scoring model to the tracker and reports',
  flags: [
    ['--apply', 'rewrite data/applications.md (default is a dry run)'],
    ['--reports', 'with --apply, also annotate each report with the model output'],
    ['--include-closed', 'with --apply, also rewrite Rejected, Discarded, Closed and SKIP rows'],
  ],
  notes: 'Dry run by default. Nothing is written without --apply.',
  writesByDefault: false,
});
const APPLY = args.has('--apply');
const REPORTS = args.has('--reports');
// A closed row's score is a record of a past decision. Re-deriving it on every --apply
// rewrote 11 June rows on 2026-11-17 during an unrelated preference change, and the dry
// run listed only live movers, so nobody saw them coming. Closed rows are now listed and
// left as recorded unless asked for explicitly.
const INCLUDE_CLOSED = args.has('--include-closed');

// Sibling modules resolve beside this file, so it runs from any directory; the
// data it reads (data/, reports/) stays relative to where it is run.
const here = (f) => new URL(f, import.meta.url).href;
const { parseScores, computeGlobal } = await import(here('audit-scores.mjs'));
const { applyModel, loadPrefs, MODEL, persistedArrangement, reportModelText } = await import(here('score-model.mjs'));

const TRACKER = join('data', 'applications.md');
const TODAY = '2026-07-27';

const DEAD = new Set(['Rejected', 'Discarded', 'Closed', 'SKIP']);
const prefs = loadPrefs();
if (!existsSync(TRACKER)) {
  console.log(`no ${TRACKER} yet — nothing to apply`);
  process.exit(0);
}
if (!prefs.length) {
  // No preferred companies is a valid profile: every preference factor is then 1.0 and
  // the other modifiers still apply. Said once, so an empty block is not mistaken for
  // one that failed to load.
  console.log('no company_preference in the profile: every preference factor is 1.0');
}

const lines = readFileSync(TRACKER, 'utf-8').split('\n');
const colmap = columnsOf(lines);
const out = [...lines];
const changes = [];
const scored = [];
const malformed = [];
const invalid = [];
let live = 0, unparsed = 0;

for (const row of trackerRows(lines, colmap)) {
  const num = String(row.num);
  const reportFile = reportFileOf(row.raw);
  const p = reportFile ? join('reports', reportFile) : null;
  if (!p || !existsSync(p)) continue;

  const text = readFileSync(p, 'utf-8');
  const s = parseScores(text);
  const base = s ? computeGlobal(s) : null;
  const dead = DEAD.has(row.status);
  if (base === null || base > 5 || base < 0) {
    if (!dead) unparsed++;
    continue;
  }
  if (!dead) live++;

  // Prefer the arrangement the report already recorded over re-deriving it. eval-write
  // computes it from the packet's clean location and persists it here, then writes a
  // location_final that is often prose. Re-deriving from that prose returns 'unknown',
  // whose factor is 1, so every onsite and hybrid row silently drifted UPWARD on each
  // run. This is what made a single --apply raise 11 rows that were already correct.
  const persistedArr = persistedArrangement(text);
  // An unrecognised persisted value throws in the model. Collect every one, finish the
  // pass so the dry run names them all, and refuse --apply below: aborting at the first
  // would hide the rest, and writing around them would leave those rows silently stale.
  let r;
  try {
    // An eval-write report is replayed on the same inputs eval-write used; see
    // reportModelText(). Only a legacy hand-written report is read whole.
    r = applyModel(base, {
      text: reportModelText(text) ?? text, company: row.company, role: row.role, prefs,
      arrangement: persistedArr, match: s.match_w_cv,
    });
  } catch (e) {
    invalid.push(`#${num} ${p}: ${e.message}`);
    continue;
  }
  const shown = parseFloat(String(row.score).replace('/5', ''));
  const next = r.final.toFixed(1);

  const rec = {
    num, co: row.company, role: row.role, status: row.status,
    from: Number.isFinite(shown) ? shown : null, base: r.base, to: r.final,
    cf: r.compFactor, pf: r.prefFactor, af: r.arrFactor,
    pref: r.pref, damped: r.damped, arr: r.arrangement, near: r.nearCommute, path: p, dead,
    compStatus: r.compStatus, fitFactor: r.fitFactor, skillsFit: r.skillsFit,
  };
  // Annotation covers every scored row, not just the ones whose tracker cell
  // moves. Keying it off `changes` left reports stale the moment the tracker
  // caught up: a second pass saw no delta and skipped the refresh, so the
  // report kept recording the factors from the run before.
  scored.push(rec);

  // Compare like for like: the tracker cell holds one decimal, so measure the
  // change against the value that will actually be written. Comparing against
  // the unrounded final makes any exact .x5 case report as moving on every run.
  if (!Number.isFinite(shown) || Math.abs(shown - parseFloat(next)) >= 0.05) {
    changes.push({
      num, co: row.company, role: row.role, status: row.status,
      from: Number.isFinite(shown) ? shown : null, base: r.base, to: r.final,
      cf: r.compFactor, pf: r.prefFactor, af: r.arrFactor,
      pref: r.pref, damped: r.damped, arr: r.arrangement, near: r.nearCommute, path: p, dead,
    });
  }

  // Rewrite the score cell, preserving original spacing. Guard first: a stray "|"
  // inside a role or note shifts every later column, and blind assignment would
  // then overwrite whatever landed in the score position — silent corruption of
  // the user's tracker. Only write into a cell that already looks like a score;
  // anything else is left untouched and reported.
  if (!/^\d(\.\d+)?\/5$/.test(row.score ?? '')) {
    malformed.push(`#${num} ${row.company} — column ${colmap.score} is "${String(row.score).slice(0, 30)}", not a score`);
    continue;
  }
  if (dead && !INCLUDE_CLOSED) continue;
  out[row.line] = setCell(row.raw, colmap, 'score', `${next}/5`);
}

const liveChanges = changes.filter((x) => !x.dead);
const floorLabel = MODEL.COMP_FLOOR > 0 ? `$${MODEL.COMP_FLOOR}K` : 'none (no comp gate)';
console.log(`scoring model applied   floor ${floorLabel}  K=${MODEL.COMP_K}  step=${MODEL.PREF_STEP}  roleDamp=${MODEL.ROLE_DAMP}  hybrid=x${MODEL.HYBRID_DAMP.toFixed(3)}`);
console.log('');
console.log(`  live rows scored        : ${live}`);
console.log(`  live rows with no block : ${unparsed}`);
console.log(`  rows whose score moves  : ${changes.length} (${liveChanges.length} live)`);
if (malformed.length) {
  console.log('');
  console.log(`  SKIPPED as malformed (${malformed.length}) — score column is not a score, row left untouched:`);
  for (const m of malformed) console.log(`    ${m}`);
}
const closedChanges = changes.filter((x) => x.dead);
if (closedChanges.length) {
  console.log('');
  console.log(`  closed rows the model would move (${closedChanges.length}) — ${INCLUDE_CLOSED ? 'WRITTEN (--include-closed)' : 'left as recorded; pass --include-closed to rewrite them'}:`);
  for (const x of closedChanges) {
    console.log(`    ${String(x.from ?? '?').padEnd(4)} -> ${x.to.toFixed(2).padEnd(5)} #${x.num.padEnd(4)} ${x.status.padEnd(9)} ${x.co.slice(0, 20).padEnd(20)} ${x.role.slice(0, 34)}`);
  }
}
console.log('');

// The shortlist is what the model exists to get right; row-level score churn
// only matters insofar as it moves this.
// Comp coverage. The gate only fires on evidence about TOTAL comp, so a row whose
// posting shows base only is UNVERIFIED, not cheap — it is ranked on its comp
// DIMENSION (scored by a human who read the whole posting) and not gated. Making
// that visible matters: an invisible "unverified" reads as "fine".
const cs = (k) => scored.filter((x) => !x.dead && x.compStatus === k).length;
console.log(`  comp evidence: ${cs('clears')} clear the floor, ${cs('gated')} gated on a stated TOTAL,`);
console.log(`                 ${cs('unverified')} UNVERIFIED (base-only figure, total unknown), ${cs('no-figure')} no figure at all`);
console.log('');

const board = changes.filter((x) => !x.dead);
const wasActionable = board.filter((x) => (x.from ?? 0) >= 4).length;
const nowActionable = board.filter((x) => x.to >= 4).length;
const gatedOut = board.filter((x) => (x.from ?? 0) >= 4 && x.to < 4);
console.log(`  of the rows that move: ${wasActionable} were >= 4.0, ${nowActionable} are now`);
if (gatedOut.length) {
  console.log(`  dropped below the line by the model (${gatedOut.length}):`);
  for (const x of gatedOut.sort((a, b) => a.to - b.to)) {
    console.log(`    ${x.from} -> ${x.to.toFixed(2)}  comp x${x.cf.toFixed(2)}  #${x.num.padEnd(4)} ${x.co.slice(0, 20).padEnd(20)} ${x.role.slice(0, 30)}`);
  }
}
console.log('');

const up = liveChanges.filter((x) => x.from !== null && x.to > x.from).sort((a, b) => (b.to - b.from) - (a.to - a.from));
const dn = liveChanges.filter((x) => x.from !== null && x.to < x.from).sort((a, b) => (a.to - a.from) - (b.to - b.from));
const fmt = (x) => `${String(x.from ?? '?').padEnd(4)} -> ${x.to.toFixed(2).padEnd(5)} base ${x.base.toFixed(2)} comp x${x.cf.toFixed(2)} pref x${x.pf.toFixed(3)}${x.damped ? '(d)' : ''} ${x.arr.padEnd(7)} #${x.num.padEnd(4)} ${x.co.slice(0, 18).padEnd(18)} ${x.role.slice(0, 32)}`;
console.log(`  biggest rises (${up.length}):`);
for (const x of up.slice(0, 12)) console.log('    ' + fmt(x));
console.log('');
console.log(`  biggest falls (${dn.length}):`);
for (const x of dn.slice(0, 12)) console.log('    ' + fmt(x));
console.log('');

if (invalid.length) {
  console.log(`  NOT SCORED, invalid report data (${invalid.length}); fix these before --apply:`);
  for (const m of invalid) console.log(`    ${m}`);
  console.log('');
}

if (!APPLY) {
  console.log('  dry run — pass --apply to write data/applications.md');
  process.exit(invalid.length ? 1 : 0);
}
if (invalid.length) {
  console.log('  refusing --apply while any report carries invalid data');
  process.exit(1);
}

copyFileSync(TRACKER, TRACKER + '.bak');
writeFileSync(TRACKER, out.join('\n'), 'utf-8');
function writeModelScores() {
  writeFileSync(join('data', 'model-scores.json'), JSON.stringify(Object.fromEntries(
    scored.filter(x => INCLUDE_CLOSED || !x.dead).map(x => [x.path.replace(/\\/g, '/'), {...x,
      reportHash: createHash('sha256').update(readFileSync(x.path)).digest('hex')}])
  ), null, 2) + '\n', 'utf-8');
}
writeModelScores();
console.log(`  wrote ${TRACKER} (backup at ${TRACKER}.bak)`);

if (!REPORTS) process.exit(0);

// Annotate each report with the model output, preserving the pre-model score.
let touched = 0, refreshed = 0;
for (const x of scored) {
  // A closed row's report is history, exactly like its tracker cell: left as recorded
  // unless --include-closed, so the two never disagree (review, PR 6).
  if (x.dead && !INCLUDE_CLOSED) continue;
  let text = readFileSync(x.path, 'utf-8');
  const m = text.match(/^([ \t]*)global(?:_score)?:\s*([\d.]+)/m);
  if (!m) continue;

  // An existing annotation must be REFRESHED, not skipped. Skipping is how a
  // report ends up recording model_comp_factor 0.49 while the tracker says the
  // score is 2.49 — the factors changed underneath it. Only global_premodel is
  // sticky: it records the score before the model was ever applied, so the very
  // first annotation wins and later passes leave it alone.
  const prior = text.match(/^[ \t]*global_premodel:\s*([\d.]+)/m);
  const premodel = prior ? prior[1] : m[2];
  if (prior) refreshed++; else touched++;

  // drop any previous model_* lines so they cannot accumulate
  text = text.replace(/^[ \t]*(global_premodel|model_base|model_comp_factor|model_pref_factor|model_arrangement|model_fit_cap|model_fit_factor):[^\n]*\n/gm, '');
  const block = [
    `${m[1]}global: ${x.to.toFixed(2)}`,
    `${m[1]}global_premodel: ${premodel}   # pre-model, ${TODAY}`,
    `${m[1]}model_base: ${x.base.toFixed(2)}`,
    `${m[1]}model_comp_factor: ${x.cf.toFixed(3)}`,
    `${m[1]}model_pref_factor: ${x.pf.toFixed(3)}`,
    `${m[1]}model_arrangement: ${x.arr}`,
    `${m[1]}model_fit_factor: ${x.fitFactor.toFixed(3)}`,
  ].join('\n');
  text = text.replace(m[0], block);
  // The stated `final:` and the header move with `global`. score-audit treats `final`
  // as the report's word, so annotating `global` alone left the old value standing and
  // `score-audit --fix` then undid this very pass, churning rows (Codex, 2026-10-29).
  text = text.replace(/^final:\s*[\d.]+/m, `final: ${x.to.toFixed(2)}`)
    .replace(/^\*\*Score:\*\*\s*[\d.]+\/5/m, `**Score:** ${x.to.toFixed(1)}/5`);
  text = text.replace(/^(\|\s*\*{0,2}final\*{0,2}\s*\|\s*)\*{0,2}[\d.]+\*{0,2}(\s*\|)/gim,
    (_, left, right) => `${left}${x.to.toFixed(2)}${right}`);
  text = text.replace(/^(\|\s*base\s*\|\s*)[\d.]+(\s*\|)/gim,
    (_, left, right) => `${left}${x.base.toFixed(2)}${right}`);
  // The factor row moves too, or a report shows the new final beside the old damp
  // (Codex, 2026-11-21: 3.70 written next to the superseded onsite x0.943).
  text = text.replace(/^\|\s*arrFactor[^|\n]*\|\s*×?[\d.]+(\s*\|)/gim,
    (_, right) => `| arrFactor (${x.arr}${x.near ? ', near commute' : ''}) | ×${x.af.toFixed(3)}${right}`);
  writeFileSync(x.path, text, 'utf-8');
}
console.log(`  reports annotated: ${touched} new, ${refreshed} refreshed`);
writeModelScores();
