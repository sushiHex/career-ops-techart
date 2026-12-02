// @ts-check
/** @typedef {import('./_types.js').Provider} Provider */

// Magnit "willhire" talent-portal provider: reads a tenant's public assignment list,
// https://<tenant>.willhire.co/jobs, which is server-rendered HTML. Built for
// Apple's contingent-workforce portal (applecontingentworkforce.willhire.co), where Apple
// hires W2 hourly contractors through Magnit; any other willhire tenant has the same page.
// No browser, no API key, no login.
//
// Measured on that board:
// * `/jobs?keyword=<kw>&page=<n>` is a plain GET (the form POSTs, but GET answers the same
//   page). 10 cards per page; the header says "Found <N> Assignments" for the WHOLE query.
// * The bare `/jobs` lists every assignment (about 190 at the time, 19 pages), so the default is the
//   whole board rather than keywords: a keyword could match 0 titles while the board
//   carried matching roles, because `keyword` matches the title only.
//   `willhire_queries` can still narrow it.
// * A page past the end answers 200 with no cards.
// * A card carries the title, `/jobs/<id>-<slug>`, one location line written
//   "<place> (<Remote|On-Site|Hybrid>)", skill chips and "Posted: Mon DD, YYYY". Pay is NOT
//   on the card: it is in the detail page's schema.org JobPosting `baseSalary` (hourly, e.g.
//   60.00 to 90.00 USD per HOUR), which req-resolve.py's JSON-LD reader
//   picks up when a row is evaluated.
//
// Assignments close fast (assignments can answer 410 within days), which is
// the argument for polling over search.
//
// Location is never decided here: "(Remote)" becomes "<place> - Remote" (a bare "Remote"
// stays "Remote"), the other arrangements keep the place, and scan.mjs's shared gate decides.
//
// The company label is the entry's `name`. Keep it one whose scan.mjs canonicalCompany() is
// the tracker's ("Apple (Contingent Workforce, ...)" is "apple"), or the requisition join
// misses rows already tracked under the parent employer's name.
//
// Failure is never silence: a page with no count header is UNREADABLE; a page that carries
// more title anchors than the parser read is PARSE LOSS; a walk that ends short of the first
// page's count is `truncated` (worded COUNT GAP when every listed card parsed); and if no
// query could be read the fetch throws.

const PAGE_SIZE = 10;  // cards per page, measured; a page carrying fewer is the last
const PAGE_LIMIT = 60; // 600 assignments per query, three times the Apple board measured
const TIMEOUT_MS = 30_000;
const PAUSE_MS = 400;

export const DEFAULT_QUERIES = [''];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const clean = (s) => String(s ?? '')
  .replace(/<[^>]+>/g, ' ')
  .replace(/&nbsp;/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;|&#x27;/g, "'").replace(/&amp;/g, '&')
  .replace(/\s+/g, ' ')
  .trim();

/** The tenant origin of an entry's careers_url, or null when it is not a willhire host. */
export function originOf(url) {
  const m = /^https?:\/\/([a-z0-9-]+\.willhire\.co)(?:[/?#]|$)/i.exec(String(url || ''));
  return m ? `https://${m[1].toLowerCase()}` : null;
}

/** "<place> (<arrangement>)" as a gate option. Exported for offline testing. */
export function locationOption(text) {
  const t = clean(text);
  const m = /^(.*?)\s*\(([^()]*)\)\s*$/.exec(t);
  if (!m) return t;
  const place = m[1].trim();
  const how = m[2].trim().toLowerCase();
  if (/remote/.test(how)) return !place || /^remote$/i.test(place) ? 'Remote' : `${place} - Remote`;
  return place || t;
}

/**
 * The cards and the query's total on one list page, or null when the page is not a list.
 * Exported for offline testing.
 * @param {string} html
 * @param {string} origin
 * @returns {{total: number, cards: {id: string, title: string, url: string, location: string, postedAt?: number}[]} | null}
 */
export function parseListPage(html, origin) {
  const text = String(html || '');
  const count = /Found\s*<span[^>]*>\s*([\d,]+)\s*<\/span>\s*Assignments/i.exec(text);
  if (!count) return null;
  const total = Number(count[1].replace(/,/g, ''));
  // Every card's title link carries id="mix_title_<n>"; the number of distinct ones is what
  // the page CARRIES, whatever the parser below makes of them.
  const carried = new Set([...text.matchAll(/\bid\s*=\s*["']mix_title_(\d+)["']/g)].map((m) => m[1])).size;
  // Each title anchor, its attributes read in any order and either quote style.
  const anchors = [...text.matchAll(/<a\b([^>]*\bid\s*=\s*["']mix_title_\d+["'][^>]*)>/gi)];
  const cards = [];
  anchors.forEach((a, i) => {
    const attrs = {};
    for (const m of a[1].matchAll(/\b([a-z-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/gi)) attrs[m[1].toLowerCase()] = m[2] ?? m[3];
    const href = /^\/jobs\/(\d+)(?:-[^"'?#]*)?$/.exec(attrs.href || '');
    const title = clean(attrs.title || '');
    if (!href || !title) return;
    // The card's other fields sit between this anchor and the next one.
    const seg = text.slice(a.index + a[0].length, i + 1 < anchors.length ? anchors[i + 1].index : undefined);
    const loc = [...seg.matchAll(/<span\b[^>]*\bclass\s*=\s*["'][^"']*\binfo-text\b[^"']*["'][^>]*>([^<]*)<\/span>/gi)]
      .map((m) => clean(m[1])).find((t) => t && !/^Posted:/i.test(t));
    const posted = /Posted:\s*([A-Z][a-z]{2} \d{1,2}, \d{4})/.exec(seg);
    const card = {
      id: href[1],
      // A title can end in a stray "|" (seen live), which would split a tracker cell.
      title: title.replace(/\s*\|\s*/g, ' ').trim(),
      url: `${origin}${attrs.href}`,
      location: loc ? locationOption(loc) : '',
    };
    const ms = posted ? Date.parse(`${posted[1]} UTC`) : NaN;
    if (Number.isFinite(ms)) card.postedAt = ms;
    cards.push(card);
  });
  return { total, cards, carried };
}

export function listUrl(origin, q, page) {
  const p = new URLSearchParams();
  if (q) p.append('keyword', q);
  if (page > 1) p.append('page', String(page));
  const qs = p.toString();
  return `${origin}/jobs${qs ? `?${qs}` : ''}`;
}

/**
 * Walk one query until a SHORT page (fewer than PAGE_SIZE cards carried), not merely until
 * the count, so an under-reported count cannot end the walk early. Any shortfall against the
 * first page's count is `truncated`, never complete. When every carried card parsed and the
 * walk ended cleanly, the message names it a COUNT GAP: Apple's board counted 191 and listed
 * the same 188 under both sort orders on 2026-11-16, which is a real and stable difference,
 * but it is still a board this tool did not see whole. A page that carried more cards than
 * the parser read is reported as parse loss, so a markup change can never pass for that gap.
 */
export async function walkQuery(ctx, origin, q, { maxPages = PAGE_LIMIT, pauseMs = PAUSE_MS } = {}) {
  const cards = [];
  const ids = new Set();
  let total = null;
  let truncated = null;
  const lost = [];
  let lastCarried = 0;
  for (let page = 1; ; page++) {
    if (page > maxPages) {
      truncated = `TRUNCATED at ${maxPages} pages: ${cards.length} of ${total}`;
      break;
    }
    if (page > 1 && pauseMs) await sleep(pauseMs);
    let parsed;
    try {
      parsed = parseListPage(await ctx.fetchText(listUrl(origin, q, page), { timeoutMs: TIMEOUT_MS }), origin);
    } catch (err) {
      if (page === 1) throw err;
      truncated = `page ${page} failed (${/** @type {any} */ (err).message}): ${cards.length} of ${total}`;
      break;
    }
    if (!parsed) {
      if (page === 1) throw new Error('assignment list page carries no "Found N Assignments" header (login wall, or the page changed shape)');
      truncated = `page ${page} unreadable: ${cards.length} of ${total}`;
      break;
    }
    // Latched from the FIRST page: past the end the header reads 0.
    if (total === null) total = parsed.total;
    if (parsed.cards.length < parsed.carried) lost.push(`page ${page} parsed ${parsed.cards.length} of ${parsed.carried} cards`);
    let fresh = 0;
    for (const c of parsed.cards) {
      if (ids.has(c.id)) continue;
      ids.add(c.id);
      cards.push(c);
      fresh++;
    }
    lastCarried = parsed.carried;
    if (parsed.carried < PAGE_SIZE) break; // the last page; completeness is judged below
    if (fresh === 0) {
      truncated = `page ${page} repeated earlier rows: ${cards.length} of ${total}`;
      break;
    }
  }
  if (lost.length) {
    truncated = [truncated, `PARSE LOSS (${lost.join(', ')}): ${cards.length} of ${total}`].filter(Boolean).join('; ');
  } else if (!truncated && cards.length < total) {
    // A partial last page means the server stopped listing on its own; an EMPTY one after a
    // full page may be a server that quit early, so it gets the plain wording.
    truncated = lastCarried > 0
      ? `COUNT GAP: counts ${total}, lists ${cards.length}, every listed card parsed`
      : `served ${cards.length} of ${total}`;
  }
  return { cards, total, truncated };
}

/** @type {Provider} */
export default {
  id: 'willhire',

  detect(entry) {
    const origin = originOf(entry.careers_url);
    return origin ? { url: `${origin}/jobs` } : null;
  },

  async fetch(entry, ctx) {
    const origin = originOf(entry.careers_url);
    if (!origin) throw new Error(`willhire: careers_url is not a <tenant>.willhire.co URL: ${entry.careers_url}`);
    const queries = Array.isArray(entry.willhire_queries) ? entry.willhire_queries.map((x) => String(x ?? '')) : DEFAULT_QUERIES;
    const pauseMs = Number.isFinite(entry.willhire_pause_ms) ? Number(entry.willhire_pause_ms) : PAUSE_MS;
    const byId = new Map();
    const problems = [];
    let read = 0;
    let firstError = null;
    for (const [i, q] of queries.entries()) {
      if (i > 0 && pauseMs) await sleep(pauseMs);
      try {
        const { cards, total, truncated } = await walkQuery(ctx, origin, q, { pauseMs });
        read++;
        for (const c of cards) if (!byId.has(c.id)) byId.set(c.id, c);
        if (truncated) problems.push(`"${q}" ${truncated}`);
        if (process.env.WILLHIRE_PROVIDER_DEBUG) console.error(`willhire: "${q}" ${cards.length}/${total}`);
      } catch (err) {
        firstError ||= err;
        problems.push(`"${q}" UNREADABLE: ${/** @type {any} */ (err).message}`);
      }
    }
    if (read === 0) throw firstError || new Error('willhire: no query could be read');
    const jobs = /** @type {any[] & {truncated?: string}} */ ([...byId.values()].filter((c) => c.title).map((c) => {
      const job = {
        title: c.title,
        url: c.url,
        company: entry.name,
        location: c.location,
        locations: c.location ? [c.location] : [],
      };
      if (c.postedAt) job.postedAt = c.postedAt;
      return job;
    }));
    if (problems.length) {
      jobs.truncated = problems.join('; ');
      console.error(`willhire: ${entry.name} ${jobs.truncated}`);
    }
    return jobs;
  },
};
