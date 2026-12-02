// board-seen.mjs: a dated ledger of every posting the zero-token scan READS, before any
// title or location filter, so a posting's age can be judged honestly.
//
// An ATS's own date is the date a posting was FIRST published, and Greenhouse and Ashby
// keep it when a req is reopened under the same id, so a role relisted last week can read
// as three years old. The only evidence that tells a reopened req from a genuinely stale
// one is whether the posting was ABSENT from a board we were reading cleanly and then came
// back, and nothing recorded that: scan-history keeps only postings that passed the
// filters, and the veto ledgers are rewritten on every scan.
//
// data/board-seen.tsv   url, board, first_seen, last_seen, relisted
// data/board-reads.tsv  board, first_read, last_read   (clean, complete reads only)
//
// `relisted` is set when a url seen before reappears after at least GAP_DAYS of absence
// during which its board was read cleanly at least once. A truncated or failed read never
// counts as evidence of absence, for the reason CLAUDE.md gives for every board sweep: a
// partial read is missing an arbitrary part of the board.
import { readFileSync, writeFileSync, existsSync, renameSync } from 'fs';
import { guardArgs } from './cli-guard.mjs';

export const SEEN_PATH = 'data/board-seen.tsv';
export const READS_PATH = 'data/board-reads.tsv';
export const GAP_DAYS = 7;

const clean = (x) => String(x ?? '').replace(/[\t\r\n]+/g, ' ').trim();
const days = (a, b) => (Date.parse(b) - Date.parse(a)) / 86400000;

function readTsv(path, cols) {
  const out = new Map();
  if (!existsSync(path)) return out;
  const lines = readFileSync(path, 'utf-8').split('\n');
  for (const ln of lines.slice(1)) {
    if (!ln.trim()) continue;
    const c = ln.split('\t');
    const rec = Object.fromEntries(cols.map((k, i) => [k, c[i] ?? '']));
    out.set(rec[cols[0]], rec);
  }
  return out;
}

function writeTsv(path, cols, map) {
  const body = [cols.join('\t'), ...[...map.values()].map(r => cols.map(k => clean(r[k])).join('\t'))];
  const tmp = path + '.tmp';
  writeFileSync(tmp, body.join('\n') + '\n');
  renameSync(tmp, path);
}

const SEEN_COLS = ['url', 'board', 'first_seen', 'last_seen', 'relisted'];
const READ_COLS = ['board', 'first_read', 'last_read'];

export function loadLedger(seenPath = SEEN_PATH, readsPath = READS_PATH) {
  return { seen: readTsv(seenPath, SEEN_COLS), reads: readTsv(readsPath, READ_COLS) };
}

// Record one board read. `complete` is false for a truncated or partial read.
export function recordBoard(ledger, board, urls, today, complete) {
  const priorRead = ledger.reads.get(board);
  for (const url of urls) {
    if (!url) continue;
    const r = ledger.seen.get(url);
    if (!r) {
      ledger.seen.set(url, { url, board, first_seen: today, last_seen: today, relisted: '' });
      continue;
    }
    // Absent for GAP_DAYS while this board was read cleanly AFTER we last saw it: the
    // posting was taken down and has come back.
    if (days(r.last_seen, today) >= GAP_DAYS && priorRead && priorRead.last_read > r.last_seen) {
      r.relisted = today;
    }
    r.last_seen = today;
  }
  if (complete) {
    ledger.reads.set(board, { board, first_read: priorRead?.first_read || today, last_read: today });
  }
}

export function saveLedger(ledger, seenPath = SEEN_PATH, readsPath = READS_PATH) {
  writeTsv(seenPath, SEEN_COLS, ledger.seen);
  writeTsv(readsPath, READ_COLS, ledger.reads);
}

// --selftest
const runAsCli = process.argv[1] && process.argv[1].endsWith('board-seen.mjs');
if (runAsCli && guardArgs({ name: 'board-seen.mjs', summary: 'board sighting ledger (library); --selftest runs its checks', flags: [['--selftest', 'run the selftest']] }).has('--selftest')) {
  let fail = 0;
  const ok = (c, m) => { if (!c) { fail++; console.log('FAIL', m); } };
  const L = { seen: new Map(), reads: new Map() };
  recordBoard(L, 'b', ['u1', 'u2'], '2026-10-01', true);
  ok(L.seen.get('u1').first_seen === '2026-10-01', 'first sighting dated');
  recordBoard(L, 'b', ['u2'], '2026-10-05', true);          // u1 absent on a clean read
  recordBoard(L, 'b', ['u1', 'u2'], '2026-10-20', true);    // u1 back after 19 days
  ok(L.seen.get('u1').relisted === '2026-10-20', 'reappearance after a clean absence is a relisting');
  ok(L.seen.get('u2').relisted === '', 'a posting seen throughout is not relisted');
  const M = { seen: new Map(), reads: new Map() };
  recordBoard(M, 'b', ['u1'], '2026-10-01', true);
  recordBoard(M, 'b', [], '2026-10-05', false);             // truncated read, u1 missing
  recordBoard(M, 'b', ['u1'], '2026-10-20', true);
  ok(M.seen.get('u1').relisted === '', 'a truncated read is not evidence of absence');
  const N = { seen: new Map(), reads: new Map() };
  recordBoard(N, 'b', ['u1'], '2026-10-01', true);
  recordBoard(N, 'b', ['u1'], '2026-10-20', true);          // gap, but board not read in between
  ok(N.seen.get('u1').relisted === '', 'a gap with no read in between proves nothing');
  console.log(`board-seen selftest: ${fail} failure(s)`);
  process.exit(fail ? 1 : 0);
}
