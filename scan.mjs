#!/usr/bin/env node

/**
 * scan.mjs — Zero-token portal scanner with a plugin-based provider layer.
 *
 * Providers live in providers/*.mjs and are loaded at startup. Each provider
 * exports a default object with:
 *   - id: string — matched against `provider:` in portals.yml
 *   - detect(entry): {url}|null — optional auto-detection from careers_url
 *   - fetch(entry, ctx): [{title,url,company,location}] — required
 *
 * Files prefixed with _ are shared helpers (e.g. _http.mjs) and are never
 * loaded as providers. Adding a new HTTP/API source = drop a *.mjs into
 * providers/. Local executable parsers use `providers/local-parser.mjs` when
 * `parser.command` + `parser.script` are set in portals.yml.
 *
 * A tracked_companies entry can set `provider:` explicitly to bypass
 * URL-based auto-detection. The `transport:` field is reserved for future
 * transports — Phase A only ships the http transport.
 *
 * Zero Claude API tokens — pure HTTP + JSON.
 *
 * Usage:
 *   node scan.mjs                  # scan all enabled companies
 *   node scan.mjs --dry-run        # preview without writing files
 *   node scan.mjs --company Cohere # scan a single company
 *   node scan.mjs --verify         # Playwright-check each new URL; drop expired postings
 *   node scan.mjs --verify --headed-fallback  # retry anti-bot-blocked URLs in a headed browser (needs a display)
 *   node scan.mjs --verify --throttle          # jittered ~5-10s gap between checks (stay under rate limits)
 *   node scan.mjs --verify --throttle=8000     # custom base gap in ms (waits base..2*base)
 */

import { trackerRows } from './tracker-rows.mjs';
import { readFileSync, writeFileSync, appendFileSync, existsSync, mkdirSync, readdirSync } from 'fs';
import { pathToFileURL, fileURLToPath } from 'url';
import path from 'path';
import yaml from 'js-yaml';

import { guardArgs, isMain } from './cli-guard.mjs';
import { makeHttpCtx } from './providers/_http.mjs';
import { buildSignals, decideLocations, effectiveLocationFilter } from './location-core.mjs';
import { ROLE_ID_TOKEN_SRC } from './req-id-core.mjs';
import { extractJobId, rowIdReader, idSetsProvablyDistinct, isGlobalId } from './role-matcher.mjs';
import { loadLedger, recordBoard, saveLedger } from './board-seen.mjs';
import { localDate } from './local-date.mjs';

const parseYaml = yaml.load;

// ── Config ──────────────────────────────────────────────────────────

const PORTALS_PATH = process.env.CAREER_OPS_PORTALS || 'portals.yml';
const SCAN_HISTORY_PATH = 'data/scan-history.tsv';
const PIPELINE_PATH = 'data/pipeline.md';
const APPLICATIONS_PATH = 'data/applications.md';
const PROVIDERS_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), 'providers');

// Ensure required directories exist (fresh setup)
mkdirSync('data', { recursive: true });

const CONCURRENCY = 10;

// ── Provider loading ────────────────────────────────────────────────

async function loadProviders(dir) {
  const providers = new Map();
  if (!existsSync(dir)) return providers;
  // Alphabetical order so detect() priority is deterministic across machines.
  const entries = readdirSync(dir)
    .filter(f => f.endsWith('.mjs') && !f.startsWith('_'))
    .sort();
  for (const file of entries) {
    const full = path.join(dir, file);
    let mod;
    try {
      mod = await import(pathToFileURL(full).href);
    } catch (err) {
      console.error(`⚠️  ${file}: failed to load — ${err.message}`);
      continue;
    }
    const p = mod.default;
    if (!p || typeof p.fetch !== 'function' || !p.id) {
      console.error(`⚠️  ${file}: skipping — default export must be { id, fetch }`);
      continue;
    }
    if (providers.has(p.id)) {
      console.error(`⚠️  ${file}: duplicate provider id "${p.id}" — keeping first`);
      continue;
    }
    providers.set(p.id, p);
  }
  return providers;
}

// Resolve which provider handles a tracked_companies entry.
// 1. Explicit `provider:` field wins (skips detect()).
// 2. local-parser when parser.command + script are configured (before API detect).
// 3. Otherwise each provider's detect() runs in load order; first hit wins.
function resolveProvider(entry, providers, { skipIds = [] } = {}) {
  if (entry.provider) {
    const p = providers.get(entry.provider);
    if (!p) return { error: `unknown provider: ${entry.provider}` };
    return { provider: p };
  }

  const localParser = providers.get('local-parser');
  if (localParser && !skipIds.includes('local-parser')) {
    try {
      const hit = localParser.detect?.(entry);
      if (hit) return { provider: localParser };
    } catch (err) {
      console.error(`⚠️  local-parser: detect() threw for "${entry.name}" — ${err.message}`);
    }
  }

  for (const p of providers.values()) {
    if (skipIds.includes(p.id)) continue;
    let hit;
    try {
      hit = p.detect?.(entry);
    } catch (err) {
      console.error(`⚠️  ${p.id}: detect() threw for "${entry.name}" — ${err.message}`);
      continue;
    }
    if (hit) return { provider: p };
  }
  return null;
}

// ── Title filter ────────────────────────────────────────────────────

/**
 * Compile one title keyword into a matcher.
 *
 * Matching is word-bounded, not substring. Substring matching silently ate real
 * roles: the negative "Intern" rejected "Internal Tools Engineer", and "Sales"
 * rejected anything with "Salesforce" in the title.
 *
 * A trailing `*` opts into stem matching for genuine prefixes ("Advertis*"
 * covers Advertising and Advertisement; "Agent*" covers Agent, Agents and
 * Agentic). Without it, the keyword must match a whole word.
 *
 * @param {string} keyword
 * @returns {(title: string) => boolean}
 */
function compileTitleKeyword(keyword) {
  const isStem = keyword.endsWith('*');
  const body = (isStem ? keyword.slice(0, -1) : keyword).toLowerCase().trim();
  if (!body) return () => false;
  // A space in a keyword also matches a hyphen: "Forward Deployed" must find
  // "Forward-Deployed", and "Real Time" "Real-Time" (2026-10-29, Astra review).
  const escaped = body.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/[\s-]+/g, '[\\s-]+');
  const tail = isStem ? '' : '(?=$|[^a-z0-9])';
  // Built once per keyword. Building it per call cost about 2s a scan: every one of
  // ~22,000 titles against ~130 keywords, and twice over for each rejected title.
  const re = new RegExp(`(^|[^a-z0-9])${escaped}${tail}`, 'i');
  return (title) => re.test(title);
}

/** True when a title passes portals.yml `title_filter`; buildTitleExplainer says why. */
export function buildTitleFilter(titleFilter) {
  const explain = buildTitleExplainer(titleFilter);
  return (title) => explain(title).pass;
}

/**
 * Explain a title decision — which keyword decided it, and how.
 *
 * Used by the reject log and _titleaudit.mjs. A filter that drops 97% of its
 * input needs to be able to say why about any single row.
 *
 * @param {object} titleFilter - The portals.yml `title_filter` block.
 * @returns {(title: string) => {pass: boolean, reason: string}}
 */
export function buildTitleExplainer(titleFilter) {
  const positive = (titleFilter?.positive || []).map(k => [k, compileTitleKeyword(k)]);
  const negative = (titleFilter?.negative || []).map(k => [k, compileTitleKeyword(k)]);
  // `override`: titles a negative must not veto. "Sales" is a sound negative and it
  // also vetoed "Pre-Sales Solutions Architect", which a profile may want in scope. An override only lifts the veto; the title still needs a positive.
  const override = (titleFilter?.override || []).map(k => [k, compileTitleKeyword(k)]);
  // ...and only the negatives named in `override_lifts`. Lifting every negative let the
  // "Applied AI" override pass "Applied AI Intern" and "Junior Solutions Engineer":
  // early-career, recruiting and account executive vetoes are never lifted.
  const liftable = new Set((titleFilter?.override_lifts || []).map(k => String(k).toLowerCase()));
  return (title) => {
    const text = String(title ?? '');
    const negs = negative.filter(([, match]) => match(text));
    const neg = negs.find(([k]) => !liftable.has(String(k).toLowerCase())) || negs[0];
    const lifted = negs.length > 0 && negs.every(([k]) => liftable.has(String(k).toLowerCase()))
      && override.some(([, match]) => match(text));
    if (neg && !lifted) {
      return { pass: false, reason: `negative "${neg[0]}"` };
    }
    if (positive.length === 0) return { pass: true, reason: 'no positive list configured' };
    const pos = positive.find(([, match]) => match(text));
    if (pos) return { pass: true, reason: `positive "${pos[0]}"` };
    return { pass: false, reason: 'no positive keyword matched' };
  };
}

// ── Location filter ─────────────────────────────────────────────────
// The scan's location decision comes from config/location.json (see location-core.mjs
// effectiveLocationFilter); portals.yml `location_filter` may only override its lists.
// buildLocationFilter below is the older public helper and keeps its generic allow/block
// contract for callers that hand it a block directly.

// Normalize a keyword list from portals.yml: tolerates a bare string
// (wrapped to a 1-item array), null/undefined (→ []), and non-string
// entries (filtered out). Survivors are lowercased, trimmed, and any
// resulting empty strings are dropped — an empty keyword would otherwise
// match every location via String.includes(''), silently bypassing the
// other tiers.
function normalizeKeywordList(value) {
  if (value == null) return [];
  const arr = Array.isArray(value) ? value : [value];
  return arr
    .filter(k => typeof k === 'string')
    .map(k => k.toLowerCase().trim())
    .filter(Boolean);
}

export function buildLocationFilter(locationFilter) {
  if (!locationFilter) return () => true;
  const signalKeys = [
    'remote_signals', 'us_wide_signals', 'us_state_signals', 'home_state_signals',
    'commute_signals', 'california_signals', 'socal_signals', 'blocked_geo', 'hard_out_metro',
  ];
  // Preserve the public helper's historical generic allow/block behavior for
  // third-party configs; portals.yml opts into the signal policy below.
  if (!signalKeys.some(key => Object.hasOwn(locationFilter, key))) {
    const scoped = normalizeKeywordList(locationFilter.always_allow_scoped);
    const always = normalizeKeywordList(locationFilter.always_allow);
    const allow = normalizeKeywordList(locationFilter.allow);
    const block = normalizeKeywordList(locationFilter.block);
    return (location) => {
      if (typeof location !== 'string' || location.trim() === '') return true;
      const lower = location.toLowerCase();
      if (scoped.some(k => lower.includes(k))) return true;
      if (block.some(k => lower.includes(k))) return false;
      if (always.some(k => lower.includes(k))) return true;
      return allow.length === 0 || allow.some(k => lower.includes(k));
    };
  }
  // Signal-policy path delegates to location-core so the scanner, the auditors
  // (_locaudit.mjs, _claimprobe.mjs) and the test suite share one implementation.
  // The boolean contract is preserved for callers that only want a predicate:
  // only a definite `reject` filters a job out. `unknown` passes, because a
  // false accept costs one line of triage while a false reject can hide a job
  // permanently — but scan() records those separately so they stay auditable.
  const signals = buildSignals(locationFilter);
  return (location, meta) => decideLocations(location, signals, meta).verdict !== 'reject';
}

/**
 * Build the full location decision function (accept / reject / unknown).
 *
 * Prefer this over buildLocationFilter inside the scanner: the three-way
 * verdict is what makes an unresolved multi-location posting distinguishable
 * from a genuinely workable one.
 *
 * @param {object} locationFilter - The portals.yml `location_filter` block.
 * @returns {(input: string|string[], meta?: object) => {verdict: string, reason: string, options: string[]}}
 */
export function buildLocationDecider(locationFilter) {
  if (!locationFilter) return () => ({ verdict: 'accept', reason: 'no filter configured', options: [] });
  const signals = buildSignals(locationFilter);
  return (input, meta) => decideLocations(input, signals, meta);
}

// ── Content filter ──────────────────────────────────────────────────
// Optional. If `content_filter` is absent from portals.yml, all jobs pass.
// Filters on the job DESCRIPTION text to separate same-titled roles with
// different stacks (a "Software Engineer" listing that mentions "PHP" vs one
// that mentions "Rust"). Semantics (case-insensitive substring, in order):
//   - Empty / whitespace-only / non-string description → PASS. The scanner is
//     zero-token and only sees descriptions a provider already returns in its
//     list payload; providers without one must never be silently dropped.
//   - any `negative` keyword present → reject
//   - `positive` empty → pass (already cleared negatives)
//   - `positive` non-empty → at least one keyword must be present
//
// Provider support: only providers whose list API ships the description for
// free (no extra per-job request, which would break the zero-token design)
// populate `job.description`. Lever (`descriptionPlain`) does today; others
// leave it empty and therefore always pass this filter.

export function buildContentFilter(contentFilter) {
  if (!contentFilter) return () => true;
  const positive = normalizeKeywordList(contentFilter.positive);
  const negative = normalizeKeywordList(contentFilter.negative);

  return (description) => {
    if (typeof description !== 'string' || description.trim() === '') return true;
    const lower = description.toLowerCase();
    if (negative.length > 0 && negative.some(k => lower.includes(k))) return false;
    if (positive.length === 0) return true;
    return positive.some(k => lower.includes(k));
  };
}

// ── Salary filter ───────────────────────────────────────────────────
// Optional. If `salary_filter` is absent from portals.yml, all salaries pass.
// Semantics:
//   - min/max are annual compensation filters (use annualized values)
//   - max: 0 means "no upper limit"
//   - If no salary data exists on a job, it passes (conservative behavior)
//   - If both currencies are known and mismatch (e.g., USD filter, EUR job), it fails
//   - Partial ranges (min only or max only) work correctly via overlap logic
// Uses null-safe checks (!= null, ??) to preserve 0 values correctly.

export function buildSalaryFilter(salaryFilter) {
  if (!salaryFilter) return () => true;

  // Coerce and validate bounds — malformed YAML must not silently mis-filter
  const min = Number(salaryFilter.min ?? 0);
  const max = Number(salaryFilter.max ?? 0);
  const filterCurrency = (salaryFilter.currency || '').trim().toUpperCase();

  if (!Number.isFinite(min) || !Number.isFinite(max) || min < 0 || max < 0) {
    console.error('Warning: salary_filter.min/max must be non-negative numbers — salary filter disabled');
    return () => true;
  }
  if (max > 0 && min > max) {
    console.error('Warning: salary_filter.min cannot exceed salary_filter.max — salary filter disabled');
    return () => true;
  }

  // If both min and max are 0, no filtering applied
  if (min === 0 && max === 0) return () => true;

  return (salary) => {
    // If no salary data exists, pass (conservative - many providers don't expose salary)
    if (!salary) return true;

    const jobMin = salary.min ?? salary.max ?? null;
    const jobMax = salary.max ?? salary.min ?? null;

    // If we have no usable salary values, pass conservatively
    if (jobMin == null && jobMax == null) return true;

    // Currency handling - reject only if BOTH currencies exist and mismatch
    const jobCurrency = (salary.currency || '').trim().toUpperCase();
    if (filterCurrency && jobCurrency && filterCurrency !== jobCurrency) {
      return false;
    }

    // Range overlap logic - reject ONLY if job is completely outside filter range
    // Job entirely below user minimum
    if (min > 0 && jobMax != null && jobMax < min) {
      return false;
    }
    // Job entirely above user maximum
    if (max > 0 && jobMin != null && jobMin > max) {
      return false;
    }

    // Otherwise pass (overlap exists or no valid range to compare)
    return true;
  };
}

// ── URL rediscovery (--rediscover-404) ──────────────────────────────
// When a tracked company's job URL returns 404/410, the role may have just
// moved to a new URL (Workday/Greenhouse rotate URLs without closing roles).
// These helpers back an opt-in search-and-reverify fallback before giving up.

// extractCareersUrlDomain returns the hostname of a company's careers_url, or
// null when it's missing/unparseable. The presence of a domain is what gates
// the fallback — broad-discovery offers without a careers_url stay ineligible.
export function extractCareersUrlDomain(careersUrl) {
  if (!careersUrl) return null;
  try {
    return new URL(careersUrl).hostname;
  } catch {
    return null;
  }
}

// resolveSearchHref unwraps a DuckDuckGo HTML redirect (`/l/?uddg=<encoded>`)
// to its real destination, so domain matching sees the actual host instead of
// duckduckgo.com. Non-redirect hrefs pass through unchanged.
function resolveSearchHref(href) {
  try {
    const u = new URL(href, 'https://duckduckgo.com');
    const isDdgHost = u.hostname === 'duckduckgo.com' || u.hostname.endsWith('.duckduckgo.com');
    if (isDdgHost && u.pathname === '/l/') {
      const target = u.searchParams.get('uddg');
      if (target) return target;
    }
  } catch {
    /* fall through to the raw href */
  }
  return href;
}

// pickRediscoveredUrl chooses the first result whose hostname *exactly* equals
// the careers domain (no substring/look-alike matches), unwrapping search-engine
// redirects first. Pure + exported so result-matching is unit-testable without
// driving a real browser. Returns null when nothing matches.
export function pickRediscoveredUrl(hrefs, domain) {
  if (!domain || !Array.isArray(hrefs)) return null;
  for (const raw of hrefs) {
    const href = resolveSearchHref(raw);
    let host;
    try {
      host = new URL(href).hostname;
    } catch {
      continue;
    }
    if (host === domain) return href;
  }
  return null;
}

// REDISCOVER_TIMEOUT_MS bounds the single fallback search so a slow or blocked
// search engine can't stall the sequential verify loop.
const REDISCOVER_TIMEOUT_MS = 10_000;

// searchForNewUrl runs one site-scoped search for a moved tracked role and
// returns a same-domain URL if found, else null. Every failure path returns
// null — the fallback must never throw into the verify loop. Leaves the page on
// a blank document so the next checkUrlLiveness call starts clean.
async function searchForNewUrl(page, offer) {
  const domain = offer.careersUrlDomain;
  if (!domain) return null;
  const query = `"${offer.title}" "${offer.company}" site:${domain}`;
  try {
    await page.goto(
      `https://html.duckduckgo.com/html/?q=${encodeURIComponent(query)}`,
      { waitUntil: 'domcontentloaded', timeout: REDISCOVER_TIMEOUT_MS },
    );
    const hrefs = await page.evaluate(() =>
      Array.from(document.querySelectorAll('a.result__a'))
        .map((a) => a.getAttribute('href'))
        .filter(Boolean),
    );
    return pickRediscoveredUrl(hrefs, domain);
  } catch {
    return null;
  } finally {
    try {
      await page.goto('about:blank');
    } catch {
      /* ignore — best-effort cleanup */
    }
  }
}

// ── Dedup ───────────────────────────────────────────────────────────

function daysBetweenIsoDates(start, end) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(start) || !/^\d{4}-\d{2}-\d{2}$/.test(end)) return null;
  const startDate = new Date(`${start}T00:00:00Z`);
  const endDate = new Date(`${end}T00:00:00Z`);
  if (startDate.toISOString().slice(0, 10) !== start || endDate.toISOString().slice(0, 10) !== end) return null;
  return Math.floor((endDate - startDate) / (1000 * 60 * 60 * 24));
}

export function shouldDedupScanHistoryRow({ firstSeen, status = 'added' }, { recheckAfterDays = null, today = localDate() } = {}) {
  // Only an `added` row expires; a skip (skipped_invalid_url, skipped_blocked_host) is permanent.
  if (status !== 'added' || recheckAfterDays == null) return true;
  const ageDays = daysBetweenIsoDates(firstSeen, today);
  return ageDays == null || ageDays < recheckAfterDays;
}

function scanHistoryPolicy(config = {}) {
  const raw = config.scan_history?.recheck_after_days;
  const parsed = Number.parseInt(raw, 10);
  return {
    recheckAfterDays: Number.isFinite(parsed) && parsed >= 0 ? parsed : null,
  };
}

export function loadSeenUrls(policy = {}) {
  const seen = new Set();
  let recheckEligible = 0;

  // scan-history.tsv
  if (existsSync(SCAN_HISTORY_PATH)) {
    const lines = readFileSync(SCAN_HISTORY_PATH, 'utf-8').split('\n');
    for (const line of lines.slice(1)) { // skip header
      const [url, firstSeen, , , , status = 'added'] = line.split('\t');
      if (!url) continue;
      if (shouldDedupScanHistoryRow({ firstSeen, status }, policy)) seen.add(url);
      else recheckEligible++;
    }
  }

  // pipeline.md — extract URLs from checkbox lines
  if (existsSync(PIPELINE_PATH)) {
    const text = readFileSync(PIPELINE_PATH, 'utf-8');
    for (const match of text.matchAll(/- \[[ x]\] (https?:\/\/\S+)/g)) {
      seen.add(match[1]);
    }
  }

  // applications.md — extract URLs from report links and any inline URLs
  if (existsSync(APPLICATIONS_PATH)) {
    const text = readFileSync(APPLICATIONS_PATH, 'utf-8');
    for (const match of text.matchAll(/https?:\/\/[^\s|)]+/g)) {
      seen.add(match[0]);
    }
  }

  return { seen, recheckEligible };
}

/**
 * Canonical company name for tracker matching.
 *
 * portals.yml decorates entries for human readability ("Crunchyroll (Sony) —
 * Applied AI (LA hybrid)", "Anduril Industries — Costa Mesa (defense-AI /
 * real-time 3D)") while data/applications.md stores the plain name. An exact
 * key therefore almost never matched for decorated entries, and roles that had
 * already been evaluated came back as new on every scan — 23 of 362 rows on the
 * 2026-08-11 scan.
 */
export function canonicalCompany(value) {
  // Brackets go BEFORE the dash split: a dash inside a parenthetical, "Zillow (Agentic AI
  // org, Zillow AI Copilot)", used to cut the string mid-paren, and the descriptive words
  // survived as part of the name (24 of 243 portals entries, 2026-10-23).
  return String(value ?? '')
    .toLowerCase()
    .replace(/\([^)]*\)/g, ' ')       // drop parentheticals
    .replace(/\[[^\]]*\]/g, ' ')      // drop [REMOTE-US]-style tags
    .split(/\s+[\u2014\u2013/]\s+/)[0]          // drop the descriptive tail, or a "Future / future.co" alias
    .replace(/[^a-z0-9]+/g, ' ')
    .replace(/\s(?:inc|llc|ltd|corp|corporation)$/, '') // "ThirdLaw Inc", "Appian Corporation"
    .trim();
}

// The token is defined in req-id-core.mjs beside the label eval-write writes into a role
// cell and the pattern role-matcher reads out of it; test-all asserts this stripper covers
// both over the real tracker and reports.
const ROLE_PAREN_WITH_ID = new RegExp(String.raw`\((?=[^)]*${ROLE_ID_TOKEN_SRC})[^)]*\)`, 'gi');
const ROLE_BARE_ID = new RegExp(ROLE_ID_TOKEN_SRC, 'gi');

/**
 * Canonical role title for tracker matching.
 *
 * Normalises punctuation and conjunctions ("&" vs "and") and strips trailing
 * requisition ids, which the tracker records and job boards usually do not.
 *
 * CAUTION: stripping the req id means two DISTINCT reqs that share a title
 * collapse to one key — NVIDIA JR2462112 and JR2525326 are both "Senior
 * Engineer - AI Agents and Systems". That is why every match is written to
 * data/already-evaluated.tsv rather than dropped silently: an over-merge stays
 * visible and recoverable instead of quietly deleting a live role.
 *
 * WHAT COUNTS AS AN ID is ROLE_ID_TOKEN_SRC from req-id-core.mjs: the shared
 * Workday pattern composed with the forms the tracker writes beside it, among them
 * a BARE number of five or more digits, which is how a Greenhouse gh_jid and a
 * Riot or Disney id are recorded, "(5349405250)". The previous rule recognised an id
 * only by a JR/R/REQ/GH prefix, so it missed the bare form and 33 roles already
 * on the tracker came back as new; and because its `r`
 * branch accepted any word, it also stripped "(Rigging)" and "(Robotics)",
 * merging titles that differ in exactly the word that tells them apart. A
 * parenthetical is now dropped whole when it CONTAINS an id, since the tracker
 * often writes the team beside it, "(Industrial Engineering, JR2878530)", and a
 * board title carries neither.
 */
export function canonicalRole(value) {
  return String(value ?? '')
    .toLowerCase()
    .replace(ROLE_PAREN_WITH_ID, ' ')
    .replace(ROLE_BARE_ID, ' ')
    .replace(/&/g, ' and ')
    .replace(/[^a-z0-9]+/g, ' ')
    .trim();
}

/**
 * Tracker rows keyed by company plus canonical title, each key holding EVERY row that
 * shares it along with that row's requisition ids.
 *
 * The title key strips ids, so two distinct reqs with one title collapse onto it. That
 * collapse used to be accepted on the grounds that each match is logged to
 * data/already-evaluated.tsv, and the log is a file nobody reads: a live in-lane posting
 * was dropped every scan as a tracked row carrying the same title and a DIFFERENT,
 * already-closed requisition id. A title match now stands
 * unless the ids PROVE a different requisition (role-matcher idSetsProvablyDistinct: same
 * numbering system, different value). See titleDupOf().
 */
export function loadSeenCompanyRoles(text = existsSync(APPLICATIONS_PATH) ? readFileSync(APPLICATIONS_PATH, 'utf-8') : '') {
  const seen = new Map();
  const idsOf = rowIdReader(path.dirname(APPLICATIONS_PATH));
  for (const row of trackerRows(text.split('\n'))) {
    const { num, company, role, score, status } = row;
    if (!company || !role) continue;
    const key = `${canonicalCompany(company)}::${canonicalRole(role)}`;
    const entry = { num: String(num), company, role, score, status, ids: idsOf(row) };
    if (seen.has(key)) seen.get(key).push(entry);
    else seen.set(key, [entry]);
  }
  return seen;
}

/**
 * The tracked row a posting duplicates by TITLE, or null.
 *
 * The title decides unless the ids prove the posting is a different requisition: both
 * sides read the SAME numbering system and disagree (CrowdStrike wd:r21535 against a row
 * holding wd:r37811). Ids from different systems prove nothing, since one Riot posting
 * reads gh:N with its ?gh_jid= query and id:N without it; treating that as a conflict
 * resurfaced tracked rows as new (Codex review, 2026-10-25).
 */
export function titleDupOf(seenRoles, key, jobId) {
  const mine = new Set(jobId ? [jobId] : []);
  for (const entry of seenRoles.get(key) || []) {
    if (!idSetsProvablyDistinct(entry.ids || new Set(), mine)) return entry;
  }
  return null;
}

/**
 * Tracker rows keyed by COMPANY plus requisition id (role-matcher's row identity set).
 *
 * The URL and title keys both miss a posting the employer re-titled on a URL spelled
 * differently: a req tracked under ".../en-US/..." came back with no locale and
 * "Senior" prepended to its title, and was listed as new. The id is the posting's identity
 * wherever both sides have one. Scoped by company because Workday counters are tenant-local.
 */
export function loadSeenReqIds(text = existsSync(APPLICATIONS_PATH) ? readFileSync(APPLICATIONS_PATH, 'utf-8') : '') {
  const seen = new Map();
  const idsOf = rowIdReader(path.dirname(APPLICATIONS_PATH));
  for (const row of trackerRows(text.split('\n'))) {
    if (!row.company) continue;
    for (const id of idsOf(row)) {
      const key = idKeyOf(row.company, id);
      if (!seen.has(key)) seen.set(key, { num: String(row.num), company: row.company, role: row.role, score: row.score, status: row.status });
    }
  }
  return seen;
}

/** The `loadSeenReqIds` key for a scanned posting, or null when its URL carries no id. */
export function reqIdKey(company, url) {
  const id = extractJobId(url);
  return id ? idKeyOf(company, id) : null;
}

/** An id that names one posting whatever the employer (role-matcher isGlobalId) is keyed
 *  without the company, which a decorated portals.yml label would otherwise defeat
 *  ("Google / Alphabet (DeepMind, ...)" is not the tracker's "Google"). */
const idKeyOf = (company, id) => isGlobalId(id) ? `*::${id}` : `${canonicalCompany(company)}::${id}`;

// ── Pipeline writer ─────────────────────────────────────────────────

function normalizeScanScalar(value) {
  return String(value ?? '')
    .replace(/[\r\n\t]+/g, ' ')
    .replace(/ {2,}/g, ' ')
    .trim();
}

function normalizeScanUrl(value) {
  return String(value ?? '').trim().split(/\s+/)[0] || '';
}

const MARKDOWN_ESCAPE_CHARS = {
  '\\': '\\\\',
  '[': '\\[',
  ']': '\\]',
};

export function sanitizeMarkdownField(value) {
  return normalizeScanScalar(value)
    .replace(/[\\[\]]/g, char => MARKDOWN_ESCAPE_CHARS[char])
    .replace(/\|/g, '/');
}

function sanitizePipelineUrl(value) {
  return normalizeScanUrl(value)
    .replace(/[\\[\]]/g, char => MARKDOWN_ESCAPE_CHARS[char])
    .replace(/\|/g, '%7C');
}

export function sanitizeTsvField(value) {
  const normalized = normalizeScanScalar(value);
  return /^[=+\-@]/.test(normalized) ? `'${normalized}` : normalized;
}

export function formatPipelineOffer(offer) {
  const url = sanitizePipelineUrl(offer.url);
  const company = sanitizeMarkdownField(offer.company);
  const title = sanitizeMarkdownField(offer.title);
  return `- [ ] ${url} | ${company} | ${title}`;
}

export function formatScanHistoryRow(offer, date, status = 'added') {
  return [
    normalizeScanUrl(offer.url),
    date,
    offer.source,
    offer.title,
    offer.company,
    status,
    // Record the RESOLVED option list when the provider produced one. The raw
    // `location` for a multi-site Workday posting is the placeholder "5
    // Locations", so recording it left history saying something the filter never
    // saw — the decision used the enriched list. That also broke _locaudit.mjs,
    // which replays this file: every enriched row replayed as an unresolved
    // placeholder and reported `unknown`, hiding what the policy actually did.
    (Array.isArray(offer.locations) && offer.locations.length
      ? offer.locations.join(' | ')
      : offer.location) || '',
  ].map(sanitizeTsvField).join('\t');
}

// Standard skeleton created on fresh install — matches the format documented
// in modes/pipeline.md and expected by /career-ops pipeline.
const PIPELINE_SKELETON = `# Pipeline — Pending URLs

Paste job URLs below as \`- [ ] {url}\` then run \`/career-ops pipeline\`.

## Pending

## Processed
`;

// Current section names (English). Legacy Spanish names are checked as fallback
// so existing pipeline.md files created before this change keep working.
const PENDING_MARKERS = ['## Pending', '## Pendientes'];
const PROCESSED_MARKERS = ['## Processed', '## Procesadas'];

export function appendToPipeline(offers) {
  if (offers.length === 0) return;

  // Auto-create with standard skeleton if missing (fresh-install guard).
  if (!existsSync(PIPELINE_PATH)) {
    writeFileSync(PIPELINE_PATH, PIPELINE_SKELETON, 'utf-8');
  }

  let text = readFileSync(PIPELINE_PATH, 'utf-8');

  const marker = PENDING_MARKERS.find(m => text.includes(m)) ?? null;
  const idx = marker !== null ? text.indexOf(marker) : -1;

  if (idx === -1) {
    // No Pending section found — insert one before Processed (or at end)
    const procIdx = PROCESSED_MARKERS.reduce((found, m) => {
      const i = text.indexOf(m);
      return (found === -1 || (i !== -1 && i < found)) ? i : found;
    }, -1);
    const insertAt = procIdx === -1 ? text.length : procIdx;
    const block = `\n## Pending\n\n` + offers.map(formatPipelineOffer).join('\n') + '\n\n';
    text = text.slice(0, insertAt) + block + text.slice(insertAt);
  } else {
    // Find the end of existing Pending content (next ## or end)
    const afterMarker = idx + marker.length;
    const nextSection = text.indexOf('\n## ', afterMarker);
    const insertAt = nextSection === -1 ? text.length : nextSection;

    const block = '\n' + offers.map(formatPipelineOffer).join('\n') + '\n';
    text = text.slice(0, insertAt) + block + text.slice(insertAt);
  }

  writeFileSync(PIPELINE_PATH, text, 'utf-8');
}

export function appendToScanHistory(offers, date, status = 'added') {
  // Ensure file + header exist. Location appended as 7th column for non-breaking
  // backward compat — older scan-history.tsv files with 6 columns still parse fine
  // since loadSeenUrls only reads column 0. `status` is parameterized so callers
  // can record verify outcomes (`skipped_expired`, etc.) without the legacy
  // `(expired)` suffix in `source`.
  if (!existsSync(SCAN_HISTORY_PATH)) {
    writeFileSync(SCAN_HISTORY_PATH, 'url\tfirst_seen\tportal\ttitle\tcompany\tstatus\tlocation\n', 'utf-8');
  }

  const lines = offers.map(o => formatScanHistoryRow(o, date, status)).join('\n') + '\n';

  appendFileSync(SCAN_HISTORY_PATH, lines, 'utf-8');
}

// ── Parallel fetch with concurrency limit ───────────────────────────

async function parallelFetch(tasks, limit) {
  const results = [];
  let i = 0;

  async function next() {
    while (i < tasks.length) {
      const task = tasks[i++];
      results.push(await task());
    }
  }

  const workers = Array.from({ length: Math.min(limit, tasks.length) }, () => next());
  await Promise.all(workers);
  return results;
}

// ── Main ────────────────────────────────────────────────────────────

async function verifyOffers(offers, { headedFallback = false, throttleBaseMs = 0, rediscover = false } = {}) {
  // Dynamic imports keep the default zero-token path free of Playwright startup
  let chromium;
  let checkUrlLiveness;
  let checkUrlLivenessWithFallback;
  let createHeadedPageProvider;
  let newLivenessPage;
  let jitteredDelayMs;
  let sleep;
  try {
    ({ chromium } = await import('playwright'));
    ({ checkUrlLiveness, checkUrlLivenessWithFallback, createHeadedPageProvider, newLivenessPage, jitteredDelayMs, sleep } = await import('./liveness-browser.mjs'));
  } catch (err) {
    throw new Error(
      `--verify requires Playwright with Chromium (run "npx playwright install chromium"): ${err.message}`,
      { cause: err },
    );
  }

  let browser;
  try {
    browser = await chromium.launch({ headless: true });
  } catch (err) {
    throw new Error(
      `--verify could not launch Chromium (run "npx playwright install chromium" or re-run without --verify): ${err.message}`,
      { cause: err },
    );
  }

  // Three permanent buckets + one transient passthrough:
  //   verified  → active pages and transient nav errors (retry next scan)
  //   expired   → classifier-confirmed dead postings (HTTP 4xx, redirect markers,
  //               body patterns, listing pages, insufficient content)
  //   dropped   → page loaded but classifier saw no Apply control. --verify is an
  //               opt-in stricter filter; keeping these defeats the purpose.
  //   invalid   → up-front URL guard rejections (malformed / non-http / private)
  const verified = [];
  const expired = [];
  const dropped = [];
  const invalid = [];
  const migrated = [];

  const headed = headedFallback ? createHeadedPageProvider(chromium) : null;
  const getHeadedPage = headed ? () => headed.get() : undefined;

  try {
    const page = await newLivenessPage(browser);
    // Sequential — project rule: never Playwright in parallel
    for (let i = 0; i < offers.length; i++) {
      const offer = offers[i];
      const { result, code, reason } = headed
        ? await checkUrlLivenessWithFallback(page, offer.url, { getHeadedPage })
        : await checkUrlLiveness(page, offer.url);
      if (result === 'expired') {
        // 404/410 on a tracked company may just be a moved role — run one
        // search + re-verify before giving up (opt-in via --rediscover-404).
        // Only http_gone (HTTP 404/410) qualifies; soft-expiry signals
        // (redirect/body/listing) are real closures, not URL moves.
        if (rediscover && code === 'http_gone' && offer.tracked && offer.careersUrlDomain) {
          const newUrl = await searchForNewUrl(page, offer);
          if (newUrl) {
            // Mirror the primary check: without the headed fallback, a
            // challenge-prone domain would flag the rediscovered URL as
            // expired just because the recheck hit the same anti-bot wall.
            const recheck = headed
              ? await checkUrlLivenessWithFallback(page, newUrl, { getHeadedPage })
              : await checkUrlLiveness(page, newUrl);
            // Require a *confirmed* live page before migrating. A transient
            // 'uncertain' (timeout/DNS/5xx) must not commit an unverified URL —
            // fall through to expired (the original 404/410 is a real closure).
            if (recheck.result === 'active') {
              migrated.push({ ...offer, url: newUrl, previousUrl: offer.url });
              console.log(`  🔄 migrated  ${offer.company} | ${offer.title} → ${newUrl}`);
              continue;
            }
          }
        }
        expired.push({ ...offer, reason });
        console.log(`  ❌ expired   ${offer.company} | ${offer.title} (${reason})`);
      } else if (result === 'uncertain' && GUARD_CODES.has(code)) {
        // Guard failures are permanent (not transient like a timeout) — record them
        // separately so they don't end up in pipeline.md but DO appear in scan-history
        // with a precise status, dedup-blocking them on subsequent scans.
        invalid.push({ ...offer, code, reason });
        console.log(`  ⛔ invalid   ${offer.company} | ${offer.title} (${reason})`);
      } else if (result === 'uncertain' && code === 'no_apply_control') {
        // Page loaded but classifier could not find an Apply control. Treat like
        // expired for routing — drop from pipeline AND record in scan-history so
        // we don't burn a verify cycle on the same URL next scan.
        dropped.push({ ...offer, reason });
        console.log(`  ⚠️ no-apply  ${offer.company} | ${offer.title} (${reason})`);
      } else {
        // 'active' or 'uncertain' due to navigation_error (transient — retry next scan)
        verified.push(offer);
        const icon = result === 'active' ? '✅' : '⚠️';
        console.log(`  ${icon} ${result.padEnd(9)} ${offer.company} | ${offer.title}`);
      }

      const wait = i < offers.length - 1 ? jitteredDelayMs(throttleBaseMs) : 0;
      if (wait) await sleep(wait);
    }
  } finally {
    if (headed) await headed.close();
    await browser.close();
  }

  return { verified, expired, dropped, invalid, migrated };
}

// Stable codes from liveness-browser's up-front URL guard. Routing dispatches
// on these codes (not on regex over reason strings) so wording can change
// without breaking the pipeline.
const GUARD_CODES = new Set(['invalid_url', 'unsupported_protocol', 'blocked_host']);

// guardStatusFor maps a guard code to the canonical scan-history status string.
function guardStatusFor(code) {
  if (code === 'blocked_host') return 'skipped_blocked_host';
  // invalid_url and unsupported_protocol both surface as malformed input
  return 'skipped_invalid_url';
}

async function main() {
  const args = guardArgs({
    name: 'scan.mjs',
    summary: 'zero-token portal scan into data/pipeline.md',
    flags: [
      ['--dry-run', 'report what would be added, write nothing'],
      ['--company <name>', 'scan only companies whose name contains this'],
      ['--verify', 'check each new posting is live before adding it'],
      ['--headed-fallback', 'with --verify, retry an anti-bot challenge in a headed browser'],
      ['--throttle[=<ms>]', 'with --verify, jittered gap between checks (default 5000ms)'],
      ['--rediscover-404', 'with --verify, look for a moved role before marking it expired'],
    ],
    notes: 'Without --dry-run this writes data/pipeline.md, data/scan-history.tsv and its veto logs in data/.',
  });
  const dryRun = args.has('--dry-run');
  const verify = args.has('--verify');
  // Opt-in: on an anti-bot challenge (e.g. pracuj.pl Cloudflare wall), retry the
  // URL in a headed browser. Off by default — headed Chromium needs a display, so
  // scheduled/unattended scans should not rely on it.
  const headedFallback = args.has('--headed-fallback');
  // --throttle or --throttle=<ms>: jittered gap between --verify checks to stay
  // under rate-based WAF limits (pracuj.pl flags the session after a few rapid
  // hits). Default base 5000ms. Off by default — most ATS feeds don't need it.
  const throttleBaseMs = args.has('--throttle') ? (Number(args.value('--throttle')) || 5000) : 0;
  // --rediscover-404: when a tracked company's URL 404/410s, search for the
  // moved role and re-verify before marking it expired. Opt-in; rides on --verify.
  const rediscover = args.has('--rediscover-404');
  const filterCompany = args.value('--company')?.toLowerCase() ?? null;

  // 1. Load providers
  const providers = await loadProviders(PROVIDERS_DIR);
  if (providers.size === 0) {
    console.error('Error: no providers loaded from providers/');
    process.exit(1);
  }

  // 2. Read portals.yml
  if (!existsSync(PORTALS_PATH)) {
    console.error('Error: portals.yml not found. Run onboarding first.');
    process.exit(1);
  }

  let rawConfig;
  try {
    rawConfig = parseYaml(readFileSync(PORTALS_PATH, 'utf-8'));
  } catch (err) {
    console.error(`Error: failed to parse ${PORTALS_PATH}: ${err.message}`);
    process.exit(1);
  }
  const config = rawConfig && typeof rawConfig === 'object' ? rawConfig : {};
  const companies = Array.isArray(config.tracked_companies) ? config.tracked_companies : [];
  const boards = Array.isArray(config.job_boards) ? config.job_boards : [];
  const explainTitle = buildTitleExplainer(config.title_filter);
  const locationDecider = buildLocationDecider(effectiveLocationFilter(config.location_filter));
  const salaryFilter = buildSalaryFilter(config.salary_filter);
  const contentFilter = buildContentFilter(config.content_filter);

  // 3. Resolve a provider for each enabled company / board
  const targets = [];
  let skippedCount = 0;
  let boardCount = 0;
  const resolveErrors = [];
  const agentHandoff = [];

  /**
   * Processes a list of configuration entries, resolves their appropriate data providers,
   * and appends valid entries to the global scanning targets list.
   * @param {Array<{ name?: string, enabled?: boolean, [key: string]: unknown }>} entries - List of entries.
   * @param {{ isBoard?: boolean }} [options={}] - Configuration options.
   */
  function resolveEntries(entries, { isBoard = false } = {}) {
    for (const entry of entries) {
      if (!entry || typeof entry !== 'object') continue;
      if (entry.enabled === false) continue;
      if (typeof entry.name !== 'string' || !entry.name.trim()) {
        console.error(`⚠️  Skipping entry — missing or non-string 'name' field: ${JSON.stringify(entry)}`);
        continue;
      }
      if (filterCompany && !entry.name.toLowerCase().includes(filterCompany)) continue;

      // An explicit `scan_method: websearch` is an instruction, not a fallback, so it
      // must be honoured BEFORE provider detection. Several entries carry an ATS-shaped
      // careers_url (Workday, Ashby, SmartRecruiters, Jobvite) whose endpoint is dead or
      // access-restricted, which is precisely why they were set to websearch. Resolving a
      // provider first silently overrode that and scanned them the broken way: Cloud
      // Imperium returned HTTP 422 and Whatnot 404 on every run.
      if (entry.scan_method === 'websearch') {
        skippedCount++;
        agentHandoff.push({
          company: entry.name,
          method: 'websearch',
          query: entry.scan_query || entry.search_query || entry.careers_url || '',
        });
        continue;
      }

      const resolved = resolveProvider(entry, providers);
      if (!resolved) {
        skippedCount++;
        continue;
      }
      
      if (resolved.error) { 
        resolveErrors.push({ company: entry.name, error: resolved.error }); 
        continue; 
      }
      
      targets.push({ ...entry, _provider: resolved.provider, _isBoard: isBoard });
      if (isBoard) boardCount++;
    }
  }

  resolveEntries(companies);
  resolveEntries(boards, { isBoard: true });

  const localParserCount = targets.filter(t => t._provider.id === 'local-parser').length;
  const companyCount = targets.length - boardCount;
  const parts = [`${companyCount} companies`];
  if (boardCount > 0) parts.push(`${boardCount} job boards`);
  parts.push(`${localParserCount} local parser`);
  parts.push(`${skippedCount} skipped — no provider matched`);
  console.log(`Scanning ${parts.join('; ')} via providers`);
  if (dryRun) console.log('(dry run — no files will be written)\n');

  // 4. Load dedup sets
  const historyPolicy = scanHistoryPolicy(config);
  const seenUrlState = loadSeenUrls(historyPolicy);
  const seenUrls = seenUrlState.seen;
  const seenCompanyRoles = loadSeenCompanyRoles();
  const seenReqIds = loadSeenReqIds();

  // 5. Fetch from each target
  const date = localDate();
  let totalFound = 0;
  let totalFilteredTitle = 0;
  let totalFilteredLocation = 0;
  let totalLocationReview = 0;
  // Every location rejection is recorded. Rejected jobs never reach
  // data/scan-history.tsv, so without this list the reject set is invisible and
  // a false reject cannot be discovered by replaying history — the audit is
  // one-directional otherwise.
  const locationRejects = [];
  // Titles vetoed by a NEGATIVE keyword — the class that can silently delete a
  // role the candidate actually wants. See the logging comment at the filter call.
  const titleVetoes = [];
  // Every posting READ, before any filter, dated per board (board-seen.mjs): the evidence
  // that tells a relisted req from a stale one on the dashboard's Age column.
  const boardLedger = dryRun ? null : loadLedger();
  // Offers skipped because the company+role is already in the tracker. Logged
  // rather than silently dropped: the canonical key strips req ids, so two
  // distinct reqs sharing a title can collapse here, and that must stay visible.
  const alreadyEvaluated = [];
  let totalFilteredSalary = 0;
  let totalFilteredContent = 0;
  let totalDupes = 0;
  const newOffers = [];
  const errors = [...resolveErrors];

  const tasks = targets.map(company => async () => {
    let provider = company._provider;
    const ctx = makeHttpCtx();
    let sourceName = provider.id === 'local-parser' ? 'local-parser' : `${provider.id}-api`;
    try {
      let jobs;
      try {
        jobs = await provider.fetch(company, ctx);
      } catch (parserErr) {
        if (provider.id !== 'local-parser') throw parserErr;
        const fallback = resolveProvider(company, providers, { skipIds: ['local-parser'] });
        if (!fallback || fallback.error) throw parserErr;
        provider = fallback.provider;
        sourceName = `${provider.id}-api`;
        jobs = await provider.fetch(company, ctx);
        errors.push({
          company: company.name,
          error: `local parser failed, used API fallback: ${parserErr.message}`,
        });
      }
      if (!Array.isArray(jobs)) {
        throw new Error(`${provider.id}: fetch() did not return an array`);
      }
      // A provider that read only part of a board says so on the array (`truncated`);
      // its jobs are still used, and the board is listed under Errors as incomplete.
      if (jobs.truncated) {
        errors.push({ company: company.name, error: `incomplete board: ${jobs.truncated}` });
      }
      totalFound += jobs.length;
      if (boardLedger) {
        try { recordBoard(boardLedger, company.name, jobs.map(j => j.url), date, !jobs.truncated); }
        catch { /* logging must never break a scan */ }
      }

      for (const job of jobs) {
        const why = explainTitle(job.title);
        if (!why.pass) {
          totalFilteredTitle++;
          // Only NEGATIVE-keyword kills are logged. "No positive matched" is
          // ~97% of rejections and is mostly genuine off-domain noise, but a
          // negative keyword vetoing a title is the dangerous class: bare
          // "Marketing" silently killed "Senior Technical Marketing Engineer",
          // a req that went on to reach interview, on every scan for months.
          if (why.reason.startsWith('negative')) {
            titleVetoes.push({ company: job.company, title: job.title, reason: why.reason, url: job.url });
          }
          continue;
        }
        // `job.locations` is the structured option list when a provider could
        // resolve one (see providers/workday.mjs); `job.location` is the raw
        // display string otherwise. Only a definite reject drops the job —
        // `unknown` passes through tagged, so an unresolved posting is triaged
        // by a human rather than silently guessed either way.
        const locationDecision = locationDecider(
          job.locations && job.locations.length ? job.locations : job.location,
          { company: job.company },
        );
        if (locationDecision.verdict === 'reject') {
          totalFilteredLocation++;
          locationRejects.push({
            url: job.url,
            company: job.company,
            title: job.title,
            location: Array.isArray(job.locations) && job.locations.length
              ? job.locations.join(' | ')
              : (job.location || ''),
            reason: locationDecision.reason,
          });
          continue;
        }
        if (locationDecision.verdict === 'unknown') totalLocationReview++;
        job.locationVerdict = locationDecision.verdict;
        if (!salaryFilter(job.salary)) {
          totalFilteredSalary++;
          continue;
        }
        if (!contentFilter(job.description)) {
          totalFilteredContent++;
          continue;
        }
        if (seenUrls.has(job.url)) {
          totalDupes++;
          continue;
        }
        const key = `${canonicalCompany(job.company)}::${canonicalRole(job.title)}`;
        const idKey = reqIdKey(job.company, job.url);
        const prior = (idKey && seenReqIds.get(idKey))
          || titleDupOf(seenCompanyRoles, key, extractJobId(job.url));
        if (prior) {
          totalDupes++;
          alreadyEvaluated.push({
            company: job.company, title: job.title, url: job.url,
            priorNum: prior.num, priorScore: prior.score, priorStatus: prior.status,
            priorRole: prior.role,
          });
          continue;
        }
        // Mark as seen to avoid intra-scan dupes
        seenUrls.add(job.url);
        const thisId = extractJobId(job.url);
        const mine = { num: '(this scan)', company: job.company, role: job.title, score: '', status: '',
          ids: new Set(thisId ? [thisId] : []) };
        if (seenCompanyRoles.has(key)) seenCompanyRoles.get(key).push(mine);
        else seenCompanyRoles.set(key, [mine]);
        if (idKey) seenReqIds.set(idKey, { num: '(this scan)', company: job.company, role: job.title, score: '', status: '' });
        // Tag with the company's careers domain so verify can offer a 404/410
        // rediscovery fallback. A null domain (no careers_url) marks the offer
        // as broad-discovery — ineligible for the fallback, per the issue scope.
        const careersUrlDomain = extractCareersUrlDomain(company.careers_url);
        newOffers.push({
          ...job,
          source: sourceName,
          tracked: Boolean(careersUrlDomain),
          careersUrlDomain,
        });
      }
    } catch (err) {
      errors.push({ company: company.name, error: err.message });
    }
  });

  await parallelFetch(tasks, CONCURRENCY);

  // 5.5. Optional liveness verification — drop expired and guard-rejected postings
  let verifiedOffers = newOffers;
  let expiredOffers = [];
  let droppedOffers = [];
  let invalidOffers = [];
  let migratedOffers = [];
  if (verify && newOffers.length > 0) {
    console.log(`\nVerifying liveness of ${newOffers.length} new offer(s) with Playwright (sequential)...`);
    const result = await verifyOffers(newOffers, { headedFallback, throttleBaseMs, rediscover });
    verifiedOffers = result.verified;
    expiredOffers = result.expired;
    droppedOffers = result.dropped;
    invalidOffers = result.invalid;
    migratedOffers = result.migrated;
    // Migrated offers re-enter the pipeline at their newly discovered URL.
    if (migratedOffers.length > 0) {
      verifiedOffers = [...verifiedOffers, ...migratedOffers];
    }
  }

  // 6. Write results
  if (!dryRun && verifiedOffers.length > 0) {
    appendToPipeline(verifiedOffers);
    appendToScanHistory(verifiedOffers, date);
  }
  // Expired postings — plus the old URLs of migrated offers — are recorded as
  // skipped_expired so subsequent scans dedup-skip the dead URLs.
  const expiredForHistory = [
    ...expiredOffers,
    ...migratedOffers.map(o => ({ ...o, url: o.previousUrl })),
  ];
  if (!dryRun && expiredForHistory.length > 0) {
    appendToScanHistory(expiredForHistory, date, 'skipped_expired');
  }
  // Pages that loaded but had no Apply control: record so we don't re-verify
  // them next scan, but never let them reach pipeline.md.
  if (!dryRun && droppedOffers.length > 0) {
    appendToScanHistory(droppedOffers, date, 'skipped_no_apply_control');
  }
  // Guard-rejected URLs (invalid / unsupported protocol / blocked host) are
  // recorded with a precise status so subsequent scans dedup-skip them via
  // loadSeenUrls, but they never reach pipeline.md.
  if (!dryRun && invalidOffers.length > 0) {
    // Group by code so the TSV reflects the actual reason category.
    const byStatus = new Map();
    for (const o of invalidOffers) {
      const status = guardStatusFor(o.code);
      if (!byStatus.has(status)) byStatus.set(status, []);
      byStatus.get(status).push(o);
    }
    for (const [status, group] of byStatus) {
      appendToScanHistory(group, date, status);
    }
  }

  // 7. Print summary
  console.log(`\n${'━'.repeat(45)}`);
  console.log(`Portal Scan — ${date}`);
  console.log(`${'━'.repeat(45)}`);
  const summaryCompanies = targets.filter(t => !t._isBoard).length;
  const summaryBoards = targets.filter(t => t._isBoard).length;
  console.log(`Companies scanned:     ${summaryCompanies}`);
  if (summaryBoards > 0) console.log(`Job boards scanned:    ${summaryBoards}`);
  console.log(`Total jobs found:      ${totalFound}`);
  if (boardLedger) {
    try { saveLedger(boardLedger); } catch { /* logging must never break a scan */ }
  }
  console.log(`Filtered by title:     ${totalFilteredTitle} removed`);
  if (titleVetoes.length > 0) {
    const byKeyword = new Map();
    for (const v of titleVetoes) byKeyword.set(v.reason, (byKeyword.get(v.reason) || 0) + 1);
    const top = [...byKeyword.entries()].sort((a, b) => b[1] - a[1]).slice(0, 3)
      .map(([reason, n]) => `${reason.replace(/^negative /, '')}×${n}`).join(', ');
    console.log(`  ...of which vetoed:  ${titleVetoes.length} by a negative keyword (${top})`);
    if (!dryRun) {
      try {
        // A --company scan writes its own file: it used to overwrite the full scan's
        // ledger, and a 53-row Netflix run replaced 5,996 vetoes the same evening
        // (2026-10-29) just as they were about to be audited.
        writeFileSync(filterCompany ? 'data/title-vetoes.partial.tsv' : 'data/title-vetoes.tsv', [
          ['company', 'title', 'reason', 'url'].join('\t'),
          ...titleVetoes.map(v => [v.company, v.title, v.reason, v.url]
            .map(x => String(x ?? '').replace(/[\t\r\n]+/g, ' ').trim()).join('\t')),
        ].join('\n') + '\n');
      } catch { /* logging must never break a scan */ }
    }
  }
  console.log(`Filtered by location:  ${totalFilteredLocation} removed`);
  if (totalLocationReview > 0) {
    console.log(`Location needs review: ${totalLocationReview} kept (unrecognized or unresolved)`);
  }
  if (locationRejects.length > 0 && dryRun) {
    console.log(`Location rejects:      ${locationRejects.length} (dry run — log not written)`);
  }
  if (locationRejects.length > 0 && !dryRun) {
    // Persisted so the reject set can be replayed and audited. Overwritten each
    // run: it describes THIS scan's decisions, not an accumulating history.
    // A --company scan writes its own file rather than replacing the full scan's ledger.
    const rejectPath = filterCompany ? 'data/location-rejects.partial.tsv' : 'data/location-rejects.tsv';
    try {
      writeFileSync(rejectPath, [
        ['url', 'company', 'title', 'location', 'reason'].join('\t'),
        ...locationRejects.map(r => [r.url, r.company, r.title, r.location, r.reason]
          .map(v => String(v ?? '').replace(/[\t\r\n]+/g, ' ').trim()).join('\t')),
      ].join('\n') + '\n');
      console.log(`Location rejects log:  ${rejectPath} (${locationRejects.length} rows)`);
    } catch (err) {
      console.log(`Location rejects log:  could not write ${rejectPath} — ${err.message}`);
    }
  }
  // Distinguish "configured and matched nothing" from "not configured at all".
  // Both printed "0 removed", so a filter that was never switched on looked
  // identical to one doing its job — and neither salary_filter nor
  // content_filter is present in portals.yml (verified 2026-08-12).
  const salaryConfigured = Boolean(config.salary_filter
    && (Number(config.salary_filter.min ?? 0) > 0 || Number(config.salary_filter.max ?? 0) > 0));
  const contentConfigured = Boolean(config.content_filter
    && Object.keys(config.content_filter).length > 0);
  console.log(`Filtered by salary:   ${salaryConfigured ? `${totalFilteredSalary} removed` : 'not configured'}`);
  console.log(`Filtered by content:  ${contentConfigured ? `${totalFilteredContent} removed` : 'not configured'}`);
  console.log(`Duplicates:            ${totalDupes} skipped`);
  if (alreadyEvaluated.length > 0) {
    console.log(`  ...already evaluated: ${alreadyEvaluated.length} matched a tracker row`);
    if (!dryRun) {
      try {
        writeFileSync('data/already-evaluated.tsv', [
          ['company', 'title', 'prior_num', 'prior_score', 'prior_status', 'prior_role', 'url'].join('\t'),
          ...alreadyEvaluated.map(a => [a.company, a.title, a.priorNum, a.priorScore, a.priorStatus, a.priorRole, a.url]
            .map(x => String(x ?? '').replace(/[\t\r\n]+/g, ' ').trim()).join('\t')),
        ].join('\n') + '\n');
      } catch { /* logging must never break a scan */ }
    }
  }
  if (historyPolicy.recheckAfterDays != null) {
    console.log(`Recheck eligible:      ${seenUrlState.recheckEligible} old scan-history URL(s)`);
  }
  if (verify) {
    console.log(`Expired (verified):    ${expiredOffers.length} dropped`);
    console.log(`Rediscovered (moved):  ${migratedOffers.length} migrated`);
    console.log(`No apply control:      ${droppedOffers.length} dropped`);
    console.log(`Invalid (guarded):     ${invalidOffers.length} dropped`);
  }
  console.log(`New offers added:      ${verifiedOffers.length}`);

  if (agentHandoff.length > 0) {
    console.log(`Agent/WebSearch handoff: ${agentHandoff.length} compan${agentHandoff.length === 1 ? 'y' : 'ies'} not handled by zero-token providers`);
    for (const item of agentHandoff.slice(0, 25)) {
      const hint = item.query ? ` — ${item.query}` : '';
      console.log(`  • ${item.company} (${item.method})${hint}`);
    }
    if (agentHandoff.length > 25) {
      console.log(`  … ${agentHandoff.length - 25} more omitted; narrow with --company or inspect portals.yml`);
    }
  }

  if (errors.length > 0) {
    console.log(`\nErrors (${errors.length}):`);
    for (const e of errors) {
      console.log(`  ✗ ${e.company}: ${e.error}`);
    }
  }

  if (verifiedOffers.length > 0) {
    console.log('\nNew offers:');
    for (const o of verifiedOffers) {
      console.log(`  + ${o.company} | ${o.title} | ${o.location || 'N/A'}`);
    }
    if (dryRun) {
      console.log('\n(dry run — run without --dry-run to save results)');
    } else {
      console.log(`\nResults saved to ${PIPELINE_PATH} and ${SCAN_HISTORY_PATH}`);
    }
  }

  console.log(`\n→ Run /career-ops pipeline to evaluate new offers.`);
  console.log('→ Share results and get help: https://discord.gg/8pRpHETxa4');
}

// Only run main() when invoked directly (`node scan.mjs`), not when imported by tests.
if (isMain(import.meta.url)) {
  main().catch(err => {
    console.error('Fatal:', err.message);
    process.exit(1);
  });
}
