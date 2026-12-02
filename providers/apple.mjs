// @ts-check
/** @typedef {import('./_types.js').Provider} Provider */

// Apple careers provider: reads the public search page, jobs.apple.com/en-us/search, which is
// SERVER-RENDERED. The page carries its whole result page as React Router hydration data,
// `window.__staticRouterHydrationData = JSON.parse("...")`, under `loaderData.search`; the
// same mechanism scripts/req-resolve.py `apple_jobs_data()` reads one posting through. No
// browser, no API key. Measured 2026-11-16 with a plain fetch and this repo's user agent.
// (Probed 2026-08-25 and recorded as not convertible: the JSON APIs are still closed to
// non-browser clients, but the HTML page is no longer an empty client shell.)
//
// `loaderData.search` holds `searchResults` (20 per page), `totalRecords`, `page`, `search`
// and `filters`, which echo what the server UNDERSTOOD: `filters.locations` lists the
// location codes it recognised and `filters.homeOffice` is true on a home-office search. Each
// page is checked against the search that asked for it (page number, location code,
// home-office flag, search term) before its rows count. An unrecognised location code answers
// 200 with total 0 and no recognised location, which is a misconfigured entry, never an empty
// office. A page past the end answers its page number with no rows and `totalRecords: 0`, so
// the total is latched from the first page (the CrowdStrike trap, live here too).
//
// Each result row is one posting AT ONE LOCATION:
//   id "235221307-0670" (position id plus a location suffix), positionId "235221307",
//   postingTitle, transformedPostingTitle (the URL slug), locations [{name, level, ...}],
//   homeOffice (true when that posting-location is home-office eligible), jobSummary,
//   postDateInGMT. Retail pipeline rows carry an id "PIPE-<n>"; Apple's own page links
//   those by position id alone (/details/143255192/<slug>), and so does this provider.
// A row that lacks a title, a numeric position id or a locations array is malformed: it is
// counted, never used, and marks the walk truncated.
// A role open in several places appears once per place with the same positionId, so rows are
// folded by positionId and every place becomes a gate option. host-ids.json keys Apple on
// that position id (`apple:235221307`). The URL is the detail page of one of the role's rows:
// a row an onsite location search returned (so the link names a place that was searched for)
// before a row only the home-office pass returned, lowest id first within each, so it is
// stable from run to run.
//
// Apple has thousands of US postings, so the provider lists LOCATIONS rather than running
// keyword searches: every page of `location=<code>` for each code in `apple_locations`
// (Apple's own slug-CODE spelling, e.g. springfield-SPR,
// capital-city-metro-area-CAPMETRO), plus, when `apple_remote` is not false, every page of
// `location=united-states-USA&homeOffice=true`. A location search also returns postings made
// at its ancestors (a Culver City search includes "Los Angeles Metro Area" and bare "United
// States" rows), which the dedup absorbs. `apple_queries` (default [""]) adds a `search=`
// term per location; an empty term lists the whole location, which a keyword list cannot
// fall behind.
//
// Location is never decided here. A row's place is its location name ("Culver City", "Los
// Angeles Metro Area"); a home-office row's place is "<name> - Remote". The list names only
// an office city for a home-office row and says nothing about how far from it the employee
// may live, so the shared gate reads a non-SoCal one as unknown (a person looks) and a SoCal
// one as inside the commute ceiling; test-all pins both verdicts.
//
// `description` is the list's own `jobSummary`, passed the way google.mjs passes its list
// text: free with the page, so content_filter may read it, and absent when empty. Pay is on
// the detail page only; req-resolve.py's Apple adapter reads it when a row is evaluated.
//
// Failure is never silence: a page with no readable hydration block, or one that answered a
// different search, is UNREADABLE; a walk runs until a SHORT page (not merely until the
// count), so an under-reported total cannot end it early; a walk that ends short of the
// first page's total, repeats a page, hits its page bound or met malformed rows is marked
// `truncated`; and if no search could be read the fetch throws.

const SEARCH_URL = 'https://jobs.apple.com/en-us/search';
const DETAIL_BASE = 'https://jobs.apple.com/en-us/details/';
const PAGE_SIZE = 20;
// 50 pages is 1000 rows per search, five times the largest SoCal location measured
// (a large metro area measured at under 200). A search still going past it says TRUNCATED.
const MAX_PAGES = 50;
const TIMEOUT_MS = 30_000;
const PAUSE_MS = 400;
const RETRY_DELAYS_MS = [2000, 6000];
const REMOTE_LOCATION = 'united-states-USA';

export const DEFAULT_QUERIES = [''];
// No default places: where a candidate can commute is the entry's to say.
export const DEFAULT_LOCATIONS = [];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const clean = (s) => String(s ?? '')
  .replace(/<[^>]+>/g, ' ')
  .replace(/&nbsp;/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;|&#x27;/g, "'").replace(/&amp;/g, '&')
  .replace(/\s+/g, ' ')
  .trim();

const HYDRATION_RE = /window\.__staticRouterHydrationData\s*=\s*JSON\.parse\(("(?:[^"\\]|\\.)*")\)/;

/** Is `r` a usable result row? */
export function validRow(r) {
  return !!r && typeof r === 'object'
    && typeof r.id === 'string' && /^\S+$/.test(r.id)
    && typeof r.postingTitle === 'string' && clean(r.postingTitle) !== ''
    && /^\d{6,}$/.test(String(r.positionId ?? ''))
    && Array.isArray(r.locations);
}

/**
 * The search block of one results page, or null when the page carries no readable one.
 * Throws when the page carries the router's own error for the search route.
 * Exported for offline testing.
 * @param {string} html
 * @returns {{rows: any[], served: number, malformed: number, total: number, page: number,
 *   recognised: string[], homeOffice: boolean, search: string} | null}
 */
export function parseSearchPage(html) {
  const m = HYDRATION_RE.exec(String(html || ''));
  if (!m) return null;
  let d;
  try {
    d = JSON.parse(JSON.parse(m[1]));
  } catch {
    return null;
  }
  if (d?.errors?.search) {
    throw new Error(`search route error in the page: ${JSON.stringify(d.errors.search).slice(0, 200)}`);
  }
  const s = d?.loaderData?.search;
  if (!s || !Array.isArray(s.searchResults)) return null;
  if (!Number.isInteger(s.totalRecords) || s.totalRecords < 0) return null;
  const page = Number(s.page);
  if (!Number.isInteger(page) || page < 1) return null;
  const rows = s.searchResults.filter(validRow);
  const locs = Array.isArray(s.filters?.locations) ? s.filters.locations : [];
  return {
    rows,
    served: s.searchResults.length,
    malformed: s.searchResults.length - rows.length,
    total: s.totalRecords,
    page,
    recognised: locs.map((l) => String(l?.code || '').toUpperCase()).filter(Boolean),
    homeOffice: s.filters?.homeOffice === true,
    search: typeof s.search === 'string' ? s.search : '',
  };
}

/** Why a parsed page is not the answer to `search` at `page`, or null when it is. */
export function mismatch(parsed, search, page) {
  if (parsed.page !== page) return `answered page ${parsed.page} for page ${page}`;
  const code = String(search.location).split('-').pop().toUpperCase();
  if (!parsed.recognised.includes(code)) return `did not apply location ${search.location}`;
  if (parsed.homeOffice !== !!search.remote) return `home-office filter ${parsed.homeOffice ? 'applied' : 'missing'}`;
  if (parsed.search.trim().toLowerCase() !== String(search.q || '').trim().toLowerCase()) return `answered search "${parsed.search}"`;
  return null;
}

/** A row's gate option: its location name, " - Remote" when home-office eligible. */
function optionsOf(row) {
  const out = [];
  for (const l of row.locations) {
    const name = clean(l?.name);
    if (!name) continue;
    out.push(row.homeOffice ? `${name} - Remote` : name);
  }
  return out;
}

/** The detail-page path id Apple's own links use for a row. */
const linkIdOf = (row) => (/^\d{6,}-\d+$/.test(row.id) ? row.id : String(row.positionId));

/**
 * Fold the rows of one role (same positionId) into a scan row. Exported for offline testing.
 * @param {any[]} rows every row seen for one positionId
 * @param {string} companyName
 * @param {Set<string>} [localIds] ids an onsite location search returned; their link wins
 */
export function toJob(rows, companyName, localIds = new Set()) {
  const rank = (r) => (localIds.has(r.id) ? 0 : 1);
  const sorted = [...rows].sort((a, b) => rank(a) - rank(b) || a.id.localeCompare(b.id));
  const head = sorted[0];
  const locations = [...new Set(sorted.flatMap(optionsOf))];
  const slug = clean(head.transformedPostingTitle).replace(/[^a-z0-9-]/gi, '');
  const posted = Date.parse(head.postDateInGMT || '');
  const job = {
    title: clean(head.postingTitle),
    url: `${DETAIL_BASE}${encodeURIComponent(linkIdOf(head))}${slug ? `/${slug}` : ''}`,
    company: companyName,
    location: locations.join(' | '),
    locations,
    description: clean(head.jobSummary) || undefined,
  };
  if (Number.isFinite(posted)) job.postedAt = posted;
  return job;
}

/** The searches an entry asks for. */
export function searchesFor(entry) {
  const list = (v, dflt) => (Array.isArray(v) ? v.map((x) => String(x ?? '')) : dflt);
  const queries = list(entry.apple_queries, DEFAULT_QUERIES);
  const locations = list(entry.apple_locations, DEFAULT_LOCATIONS).map((s) => s.trim()).filter(Boolean);
  const out = [];
  for (const q of queries) {
    for (const location of locations) out.push({ q, location, remote: false });
    if (entry.apple_remote !== false) out.push({ q, location: REMOTE_LOCATION, remote: true });
  }
  return out;
}

export function searchUrl({ q, location, remote }, page) {
  const p = new URLSearchParams();
  if (q) p.append('search', q);
  p.append('location', location);
  if (remote) p.append('homeOffice', 'true');
  if (page > 1) p.append('page', String(page));
  return `${SEARCH_URL}?${p.toString()}`;
}

const label = (s) => `${s.q ? `"${s.q}" ` : ''}${s.remote ? 'US home-office' : s.location}`;

async function fetchPage(ctx, url) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await ctx.fetchText(url, { timeoutMs: TIMEOUT_MS, headers: { 'accept-language': 'en-US,en;q=0.9' } });
    } catch (err) {
      const st = /** @type {any} */ (err)?.status;
      if ((st !== 429 && st !== 503) || attempt >= RETRY_DELAYS_MS.length) throw err;
      await sleep(Math.min(/** @type {any} */ (err).retryAfterMs ?? RETRY_DELAYS_MS[attempt], 30_000));
    }
  }
}

/**
 * Walk one search until a short page. Returns its valid rows and, when the walk is not
 * known complete, why.
 */
export async function walkSearch(ctx, search, { maxPages = MAX_PAGES, pauseMs = PAUSE_MS } = {}) {
  const rows = [];
  const ids = new Set();
  let total = null;
  let truncated = null;
  let malformed = 0;
  // A refusal on a LATER page keeps the rows already read but must still stop the
  // remaining searches, so it is reported apart from an ordinary truncation.
  let rateLimited = false;
  for (let page = 1; ; page++) {
    if (page > maxPages) {
      truncated = `TRUNCATED at ${maxPages} pages: ${rows.length} of ${total}`;
      break;
    }
    if (page > 1 && pauseMs) await sleep(pauseMs);
    let parsed;
    try {
      parsed = parseSearchPage(await fetchPage(ctx, searchUrl(search, page)));
    } catch (err) {
      if (page === 1) throw err;
      truncated = `page ${page} failed (${/** @type {any} */ (err).message}): ${rows.length} of ${total}`;
      rateLimited = /** @type {any} */ (err)?.status === 429;
      break;
    }
    if (!parsed) {
      if (page === 1) throw new Error('search page carries no readable hydration data (bot check, or the page changed shape)');
      truncated = `page ${page} unreadable: ${rows.length} of ${total}`;
      break;
    }
    if (page === 1 && parsed.recognised.length === 0) {
      // Apple answers an unknown location code with 200 and total 0. That is a typo in
      // the entry, not an empty office.
      throw new Error(`location "${search.location}" was not recognised by jobs.apple.com (use its slug-CODE form)`);
    }
    const wrong = mismatch(parsed, search, page);
    if (wrong) {
      if (page === 1) throw new Error(`the page answered a different search: ${wrong}`);
      truncated = `page ${page} answered a different search (${wrong}): ${rows.length} of ${total}`;
      break;
    }
    // Latched from the FIRST page: past the end Apple answers totalRecords 0.
    if (total === null) total = parsed.total;
    malformed += parsed.malformed;
    let fresh = 0;
    for (const r of parsed.rows) {
      if (ids.has(r.id)) continue;
      ids.add(r.id);
      rows.push(r);
      fresh++;
    }
    if (parsed.served < PAGE_SIZE) break; // the last page; completeness is judged below
    if (fresh === 0) {
      truncated = `page ${page} repeated earlier rows: ${rows.length} of ${total}`;
      break;
    }
  }
  if (!truncated && rows.length < total) truncated = `served ${rows.length} of ${total}`;
  if (malformed) truncated = [truncated, `${malformed} malformed row(s) skipped`].filter(Boolean).join('; ');
  return { rows, total, truncated, rateLimited };
}

/** @type {Provider} */
export default {
  id: 'apple',

  detect(entry) {
    const url = entry.careers_url || '';
    return /^https?:\/\/jobs\.apple\.com\/[a-z]{2}-[a-z]{2}\/search\/?(?:[?#]|$)/i.test(url)
      ? { url: SEARCH_URL }
      : null;
  },

  async fetch(entry, ctx) {
    const searches = searchesFor(entry);
    if (!searches.length) throw new Error('apple: the entry asks for no searches');
    const byPosition = new Map();
    const localIds = new Set();
    const problems = [];
    let read = 0;
    let firstError = null;
    // `apple_pause_ms` tunes the spacing between requests (tests pass 0).
    const pauseMs = Number.isFinite(entry.apple_pause_ms) ? Number(entry.apple_pause_ms) : PAUSE_MS;
    for (const [i, s] of searches.entries()) {
      if (i > 0 && pauseMs) await sleep(pauseMs);
      try {
        const { rows, total, truncated, rateLimited } = await walkSearch(ctx, s, { pauseMs });
        read++;
        for (const r of rows) {
          const key = String(r.positionId);
          if (!byPosition.has(key)) byPosition.set(key, new Map());
          byPosition.get(key).set(r.id, r);
          if (!s.remote) localIds.add(r.id);
        }
        if (truncated) problems.push(`${label(s)} ${truncated}`);
        if (process.env.APPLE_PROVIDER_DEBUG) console.error(`apple: ${label(s)} ${rows.length}/${total}`);
        if (rateLimited) {
          problems.push(`stopped after a 429; ${searches.length - i - 1} search(es) not run`);
          break;
        }
      } catch (err) {
        firstError ||= err;
        problems.push(`${label(s)} UNREADABLE: ${/** @type {any} */ (err).message}`);
        if (/** @type {any} */ (err)?.status === 429) {
          problems.push(`stopped after a 429; ${searches.length - i - 1} search(es) not run`);
          break;
        }
      }
    }
    if (read === 0) throw firstError || new Error('apple: no search could be read');
    const jobs = /** @type {any[] & {truncated?: string}} */ (
      [...byPosition.values()].map((m) => toJob([...m.values()], entry.name, localIds)).filter((j) => j.title));
    if (problems.length) {
      jobs.truncated = problems.join('; ');
      console.error(`apple: ${entry.name} ${jobs.truncated}`);
    }
    return jobs;
  },
};
