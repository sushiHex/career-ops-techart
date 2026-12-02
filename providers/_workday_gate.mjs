// The zero-token scan's side of scripts/_workday_gate.py: one cool-down file, two readers.
// Files prefixed with _ are never loaded as providers by scan.mjs.
//
// Workday answers too much traffic with a Cloudflare bot CHALLENGE (HTTP 429 or 403 with a
// `cf-mitigated` header), not a rate limit. The Python sweep records a refused host and
// leaves it alone for hours. Until 2026-12-02 this scan knew nothing of that record, so it
// went on asking a host the sweep had just been told to stop asking. A challenge is never
// retried and never worked around; the host is NOT READ until its cool-down ends.
//
// State (data/workday-throttle.json), shared with the Python gate:
//   { "<host>": { "strikes": n, "until": epoch_s, "refused_at": epoch_s, "sites": {...} } }

import { readFileSync, writeFileSync, renameSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

// The env override is for tests: a suite must never read or write the real cool-downs.
export const STATE_PATH = process.env.WORKDAY_THROTTLE_STATE
  || join(dirname(fileURLToPath(import.meta.url)), '..', 'data', 'workday-throttle.json');
// Same steps as COOL_S in scripts/_workday_gate.py; test-all asserts the two are equal.
export const COOL_S = [6 * 3600, 12 * 3600, 24 * 3600];

/** The state object, {} when the file is absent. An unreadable file THROWS: treating it as
 *  empty would open every host the file says to leave alone. */
export function readState(path = STATE_PATH) {
  let text;
  try {
    text = readFileSync(path, 'utf-8');
  } catch (err) {
    if (/** @type {any} */ (err)?.code === 'ENOENT') return {};
    throw new Error(`workday: ${path} is unreadable (${/** @type {any} */ (err)?.message}); fix or delete it`);
  }
  let data;
  try { data = JSON.parse(text); } catch { data = null; }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error(`workday: ${path} does not hold a JSON object; fix or delete it`);
  }
  return data;
}

/** Epoch seconds until which `host` must not be asked, or 0. */
export function coolingUntil(host, { path = STATE_PATH, now = Date.now() / 1000 } = {}) {
  const until = Number(readState(path)[host]?.until) || 0;
  return until > now ? until : 0;
}

/** Record a refusal: read what is on disk NOW, change one host, write it back. */
export function recordRefusal(host, { path = STATE_PATH, now = Date.now() / 1000 } = {}) {
  const state = readState(path);
  const rec = state[host] || {};
  const strikes = Math.min(Number(rec.strikes) || 0, COOL_S.length - 1);
  state[host] = { ...rec, strikes: strikes + 1, until: now + COOL_S[strikes], refused_at: now };
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.${process.pid}.tmp`;
  writeFileSync(tmp, JSON.stringify(state, null, 1));
  renameSync(tmp, path);
  return state[host].until;
}

/** True for the answer that means stop: a 429, or a challenge under any status. */
export function isRefusal(err) {
  return Boolean(err?.challenge) || err?.status === 429;
}
