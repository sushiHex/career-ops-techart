#!/usr/bin/env python
"""req-resolve.py — resolve posting URLs across every ATS the board actually uses.

Checking sixty reqs by hand is what makes a triage backlog permanent. Each ATS
publishes the same three facts through a different endpoint, so this normalises
them: is it live, where is it, what does it pay.

Supported: Greenhouse, Ashby, Lever, Workday (any tenant), Netflix/Eightfold.
Anything else returns UNSUPPORTED rather than a guess, because a wrong location
verdict is worse than a missing one under a hard no-relocation constraint.

Reads a JSON array of {url, role, source} on stdin, or URLs as arguments.

  node pipeline-audit.mjs --rank --json | python scripts/req-resolve.py --stdin
"""
import datetime, html, json, os, re, subprocess, sys, threading
import urllib.request, urllib.error, urllib.parse

# `from _httpctx import ...` resolves only because sys.path[0] is this file's directory
# when it is run as a script. Loaded through importlib from anywhere else, which is how
# eval-prep, check-remote and the test suite reach it, that import raises
# ModuleNotFoundError instead. Put the directory on the path first so the module works the
# same whichever way it is entered.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from _httpctx import tls_context, is_tls_failure
# Ashby's posting API is opt-in per organisation, so a 404 from it settles nothing. The
# board page carries every posting in window.__appData, and find-ats.py and
# providers/ashby.mjs both already fall back to it. Share the one brace matcher.
import _ashby_embed  # noqa: E402  (same directory; sys.path is set two lines up)
ROOT = os.path.dirname(_HERE)


def _req_id_from_sweep():
    """The Workday requisition pattern, READ from the one sanctioned Python copy.

    That pattern has already been written out in four spellings and every divergence was
    a silent miss rather than an error, so a fifth copy here is the thing to avoid.
    pipeline-audit.mjs --selftest reads scripts/workday-sweep.py and asserts its REQ_ID
    SOURCE is character-for-character equal to req-id-core.mjs, so taking the text from
    that file keeps this consumer inside an assertion that already exists.

    The module cannot simply be imported the way eval-blockers.py imports it: workday-sweep
    pulls in eval-prep, and eval-prep imports THIS file, so the import is circular. Reading
    the source is the same single source of truth without the cycle.

    There is deliberately no fallback pattern. A fallback would be a fifth copy, and a
    fifth copy is exactly the silent divergence this is meant to prevent.
    """
    src = open(os.path.join(_HERE, "workday-sweep.py"), encoding="utf-8",
               errors="replace").read()
    m = re.search(r'REQ_ID = re\.compile\(\s*r"([^"]+)"\s*\)', src)
    if not m:
        raise RuntimeError(
            "scripts/workday-sweep.py no longer declares REQ_ID as one raw string; "
            "req-resolve reads the requisition pattern from there rather than keeping "
            "a fifth copy of it")
    # Compiled case-INSENSITIVELY, which is a composition of the shared pattern rather
    # than a redefinition of it: the source text is untouched and the selftest asserts it
    # still matches workday-sweep.py character for character. The flag is needed because
    # a Workday FRONT END does not have to spell the id the way the tenant does, and
    # careers.salesforce.com writes /en/jobs/jr343369/ in lower case, which the shared
    # pattern misses entirely. The sweeps read the id out of a CXS externalPath, where it
    # is always upper case, so they never needed this.
    return re.compile(m.group(1), re.I)


WD_REQ_ID = _req_id_from_sweep()

# How far a tenant's fuzzy `searchText` result set is walked before the question is handed
# back unanswered. Five pages is generous for a query that is a requisition id: the exact
# match ranks at or near the top on every tenant seen so far, and a board that serves more
# than a hundred results for one id is not a search this file should be closing a row on.
WD_SEARCH_LIMIT = 20
WD_SEARCH_PAGES = 5

# A Workday path segment that is a LOCALE and not a site name. By SHAPE, never by length:
# Autodesk's real site is `Ext`, so a length bound mistakes a site for a locale, and a
# locale-only url (`.../nvidia.wd5.myworkdayjobs.com/en/job/...`) mistakes the locale for
# a site and fabricates a CXS path whose 404 is about the fabrication. Both directions cost
# real rows, and both are recorded in CLAUDE.md.
#
# THE SOURCE, and inbox-liveness.py reads it from here rather than keeping a second copy.
# That file's selftest asserts it holds no copy of its own, because four hand copies of the
# requisition pattern have already drifted in this repo and every divergence was a silent
# miss rather than an error.
WD_LOCALE = r"[a-z]{2}(?:-[a-z]{2})?"
WD_LOCALE_ONLY = re.compile(rf"^{WD_LOCALE}$", re.I)

# A Workday posting URL: tenant, data centre, optional locale, site, job path. The optional
# locale is read by the same SHAPE as WD_LOCALE_ONLY, never by length. A url carrying a
# locale and NO site still parses here, with the locale in the site position, and every
# caller refuses that by asking WD_LOCALE_ONLY about the site before building a CXS path.
WD_POSTING_URL = re.compile(
    rf"https://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:(?i:{WD_LOCALE})/)?([^/]+)/(job/.+)$")

# Workday's OTHER public host for the same posting, which LinkedIn apply buttons use:
# `https://wd1.myworkdaysite.com/en-US/recruiting/<tenant>/<site>/job/...`. Nothing here
# recognised it, so such a posting came back untitled with company "wd1".
# It is the same tenant, site and job path, and the CXS endpoint answers on the
# myworkdayjobs host, so it is rewritten to that form rather than given its own adapter.
WD_SITE_URL = re.compile(
    rf"^https?://(wd\d+)\.myworkdaysite\.com/(?:(?i:{WD_LOCALE})/)?recruiting/([\w-]+)/([^/?#]+)/(job/[^?#]+)",
    re.I)


def canonical_workday_url(url):
    """A myworkdaysite.com posting url in the myworkdayjobs.com form; anything else as is.

    A WRAPPER is left exactly as it is: the rewrite drops the query, and a query carrying
    another posting's address is the evidence wraps_another_url() reads (Codex, 2026-10-30).
    The tenant's underscore is a hyphen in the HOSTNAME (`osv_a10networks` is host
    `osv-a10networks`); cxs_base() puts the underscore back in the CXS path."""
    s = str(url or "").strip()
    m = WD_SITE_URL.match(s)
    if not m or wraps_another_url(s):
        return url
    wd, tenant, site, path = m.groups()
    return f"https://{tenant.replace('_', '-')}.{wd.lower()}.myworkdayjobs.com/{site}/{path}"

# Workday requisition ids the SHARED pattern does not cover, because they carry no prefix:
# Disney's are bare numbers (`..._10414222`, sometimes with a `-1` facet suffix). A bare
# number is ambiguous anywhere else, which is why WD_REQ_ID refuses it; it is unambiguous
# HERE because its position is fixed by the Workday posting path and every comparison is
# scoped to one tenant's own search. inbox-liveness reads Workday ids through this too.
#
# It reads ANY id in that position, not one tenant's spelling, because every tenant met so
# far has its own: Cotality `_REQ19351` (the R of REQ is followed by letters, so the shared
# pattern cannot read it), Snap's quarterly evergreen `_H226SWEGML5` and `_Q426SWEML5-1`.
# Each one unreadable meant every row on that tenant resolved "unknown" for ever, reported as
# an unreadable SEARCH that had never been sent (2026-10-27).
#
# A reader that loose is only safe at the one POSITION a requisition occupies, because the
# id it reads is searched for and a clean absence CLOSES the row. Searched across the whole
# string, `job/US_CA2026/Role_H226SWEGML5` read the LOCATION token `CA2026`, a fragment such
# as `#panel_ABC123` read `ABC123`, and either one walked the tenant for the wrong id and
# closed a live posting (Codex, 2026-10-27). So it reads only the posting SEGMENT (the one
# after `job/<location>/`, else the last), only after its LAST underscore, query and
# fragment cut first. The id must carry a digit and run six characters, so a title word is
# never an id. A trailing `-N` is Workday's facet suffix only at one or two digits: whether
# `ABC123-456` is one id or an id plus a suffix is not decidable here, so it reads nothing
# and the row stays unknown rather than being matched against the wrong requisition.
WD_BARE_ID = re.compile(r"_((?=[A-Za-z]*\d)[A-Za-z0-9]{6,}?)(?:-\d{1,2})?$")


def _wd_posting_segment(path):
    """The path segment that carries a Workday posting's slug and requisition, or ''."""
    segs = [s for s in re.split(r"[?#]", path or "", maxsplit=1)[0].split("/") if s]
    low = [s.lower() for s in segs]
    if "job" in low and low.index("job") + 2 < len(segs):
        return segs[low.index("job") + 2]
    return segs[-1] if segs else ""


def workday_req(path):
    """The requisition id in a Workday posting path, as written, or None.

    Shared pattern first, so JR / R / 26WD keep the one definition this repo has; the
    bare-number fallback runs only when that finds nothing. Compare results through
    canon_req(). Both sides of a membership test must be read by THIS rule, or an id one
    side can read and the other cannot reads as an absence.
    """
    m = WD_REQ_ID.search(path or "")
    if m:
        return m.group(0)
    seg = _wd_posting_segment(path)
    m = WD_BARE_ID.search("_" + seg.rsplit("_", 1)[-1]) if "_" in seg else None
    return m.group(1) if m else None


def canon_req(s):
    """One requisition, one id. `R-13733`, `R_13733` and `r13733` are the same req.

    A hand copy of canon_req() in workday-sweep.py, and deliberately so: that module
    imports eval-prep, which imports THIS file, so importing it back would be a cycle.
    What must never be duplicated is the PATTERN, and it is not: WD_REQ_ID above is read
    out of workday-sweep's own source text and the selftest asserts the two still match
    character for character. This is a three-character normaliser, not a definition of
    what a requisition looks like.
    """
    return str(s or "").upper().replace("-", "").replace("_", "")

# Job titles are not ASCII. One board carries a Japanese title, and the default
# Windows stdout codec (cp1252) raises on it, taking the whole run down after all
# the network work is already done. Force UTF-8 on the way out.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
HDRS = {"User-Agent": UA, "Accept": "application/json"}
# Not every employer writes a dollar sign. NVIDIA posts "184,000 USD - 287,500 USD",
# so a $-anchored pattern dropped its bands entirely and every NVIDIA req came back
# with no comp at all.
#
# An amount is FIVE DIGITS, not five characters. `[\d,]{5,}` counted the comma, so
# Handshake's "$2,000 learning stipend" read as pay, and because a body figure outranks
# the ATS's structured band in prefer_structured(), the posting's real "$200K - $350K"
# never reached eval-prep (2026-10-19). Cents are optional: Riot writes
# "$229,200.00 - $319,500.00", and without them the range split into two lone figures.
_AMT = r"(?:\d{2,3}(?:,\d{3})+|\d(?:,\d{3}){2,}|\d{5,})(?:\.\d{2})?"
# Amazon writes the currency ONCE, after the range: "154,200.00 - 208,600.00 USD
# annually", which neither form read, so every amazon.jobs band was lost (2026-10-29).
PAY = re.compile(
    rf"\$\s?{_AMT}(?:\s*(?:-|to|–|\u2014)\s*\$?\s?{_AMT})?"
    # ...but never a range that names a shorter period: "35,000 - 40,000 USD per month"
    # is not an annual band (Codex, 2026-10-29).
    rf"|{_AMT}\s*(?:-|to|–|\u2014)\s*{_AMT}\s*USD"
    r"(?!\s*(?:per|/|an?|each)\s*(?:month|mo|week|wk|day|hour|hr)s?\b|\s*(?:monthly|weekly|daily|hourly)\b)"
    r"|[\d,]{6,}\s*USD(?:\s*(?:-|to|–|—)\s*[\d,]{6,}\s*USD)?")
TAG = re.compile(r"<[^>]+>")

# Host labels that describe the page rather than the company. careers.roblox.com is
# roblox; unity.com is still unity.
HOST_NOISE = {"www", "careers", "career", "jobs", "job", "boards", "board",
              "apply", "hire", "hiring", "work", "com", "io", "ai", "co",
              "net", "org", "dev", "gg", "us", "inc"}
# Eightfold tenants whose apply-API `domain` parameter this file RECORDS rather than
# derives, because it is not derivable: explore.jobs.netflix.NET answers to netflix.COM,
# mercadolibre.eightfold.ai publishes mercadolibre.com, and anywhere.eightfold.ai
# publishes volkscience.com. A recorded domain is declared evidence and its 404 may close
# a row; a domain this code derived from the hostname may never close one. Add a host here
# only once its apply API has actually been seen to answer.
EIGHTFOLD_DOMAINS = {
    "explore.jobs.netflix.net": "netflix.com",
    "jobs.nvidia.com": "nvidia.com",       # verified 2026-09-20, HTTP 200
    "apply.careers.microsoft.com": "microsoft.com",   # verified 2026-10-29, HTTP 200
}
# Hosts belonging to an ATS rather than to an employer. A portals.yml entry is identified
# by the company's OWN domain, so these must never be read as its identity: indexing them
# would file every Greenhouse-hosted employer in the file under the key "greenhouse" and
# hand back the wrong company's board slug.
ATS_HOST = re.compile(
    r"greenhouse\.io|ashbyhq\.com|lever\.co|myworkdayjobs\.com|smartrecruiters\.com|"
    r"breezy\.hr|workable\.com|successfactors|jobvite|eightfold|gem\.com|avature|"
    r"icims\.com|taleo\.net|github\.careers|jobs\.netflix\.net|jobs\.apple\.com|"
    # Rippling by its ATS host only: rippling.com itself is an employer's own domain.
    r"amazon\.jobs|ats\.rippling\.com|oraclecloud\.com", re.I)
# The same vendors as they appear INSIDE A PATH, which is where a redirect puts its
# destination when it drops the scheme. Deliberately NOT ATS_HOST, and the difference is
# the point: that pattern answers "is this parsed HOSTNAME a vendor's" and is loose on
# purpose, carrying `successfactors`, `jobvite`, `eightfold` and `avature` with no domain
# at all, which is correct against a host and wrong against a path. Matching those loose
# forms in a path would call `careers.acme.com/successfactors/job/x/123456` a wrapper when
# it is a company's own page with a telling folder name. So every entry here is a real
# hostname ending in its real suffix, and it must be followed by a path separator, which
# is what a redirect destination always has.
ATS_IN_PATH = re.compile(
    r"(?<![\w.-])(?:[\w-]+\.)*(?:greenhouse\.io|ashbyhq\.com|lever\.co"
    r"|myworkdayjobs\.com|smartrecruiters\.com|breezy\.hr|workable\.com"
    r"|successfactors\.com|jobvite\.com|eightfold\.ai|avature\.net|icims\.com"
    r"|taleo\.net|github\.careers|amazon\.jobs|apple\.com|netflix\.net"
    r"|ats\.rippling\.com|jobs\.gem\.com|oraclecloud\.com)[/?#]", re.I)
# Every spelling of a Greenhouse board URL that portals.yml actually carries: the
# zero-token api: line, the job-boards/boards careers_url, and the embed snippet.
GH_SLUG = re.compile(
    r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)"
    r"|(?:job-boards|boards)\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([\w-]+)")
# The other providers' board slugs, for naming an employer by its board: Ashby, Lever,
# Workable and SmartRecruiters. Greenhouse's come from GH_SLUG, which knows the embed
# spelling; a Workday tenant is recorded separately, in `workday`.
BOARD_SLUG = re.compile(
    r"(?:jobs\.ashbyhq\.com/|jobs\.lever\.co/|apply\.workable\.com/|jobs\.smartrecruiters\.com/)"
    r"([\w-]+(?:\.[\w-]+)*)")
# An Ashby org declared in portals.yml; dotted slugs (kraken.com, magic.dev) included.
ASHBY_ORG = re.compile(r"jobs\.ashbyhq\.com/([\w-]+(?:\.[\w-]+)*)")
# The snippet a company-hosted careers page uses to embed its Greenhouse board. BOTH
# spellings have to be here. The standard loader is
# `boards.greenhouse.io/embed/job_board/js?for=SLUG`, and a pattern that knew only the
# older `embed/job_board?for=` failed its optional group against it, so ([\w-]+) captured
# the literal word "embed", probed a board named embed, and reported "no valid board" for
# a company that was on Greenhouse the whole time.
GH_EMBED = re.compile(
    r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([\w-]+)"
    r"|greenhouse\.io/embed/job_board(?:/js)?\?for=([\w-]+)")
# Path words that are never a board slug. Whichever greenhouse.io URL shape appears first
# on the page wins, so a stray one has to be skipped rather than probed: probing "embed"
# costs a request and, worse, reads as a discovery.
GH_NOT_A_SLUG = {"embed", "job_board", "js", "jobs", "v1", "boards", "job-boards"}
_PORTALS = None


def portals_path():
    """The user's portals.yml, or CAREER_OPS_PORTALS when set. The selftests point that at
    test-fixtures/portals.yml: portals.yml is User Layer and absent on a fresh clone,
    so a suite that read it passed only on a machine that already had one."""
    return os.environ.get("CAREER_OPS_PORTALS") or os.path.join(ROOT, "portals.yml")


def discover_board(page_html):
    """The Greenhouse board slug a careers page embeds, or None."""
    for a, b in GH_EMBED.findall(page_html or ""):
        slug = a or b
        if slug and slug not in GH_NOT_A_SLUG:
            return slug
    return None


# The prefix every host-shaped adapter carries, so that its host must BE this url's host
# rather than a host mentioned somewhere along it. `ou` cuts the query and the fragment,
# which is not enough on its own: a tracking url can carry the embedded address in its
# PATH, and if it does so without a second scheme then wraps_another_url() cannot see it
# either. Anchoring is what closes that, and it is the same fix inbox-liveness.py took for
# its board routes earlier. A new adapter that forgets this is caught by the
# structural check in --selftest, not by hoping someone notices.
OUTER_HOST = r"^https?://(?:www\.)?"
REMOTE = re.compile(r"\bremote\b", re.I)


def says_remote(*texts):
    """True when any of `texts` names remote work."""
    return any(REMOTE.search(t or "") for t in texts)


# Both public SmartRecruiters URL shapes. The `/postings/` segment is not exotic: this
# pipeline MINTS it, because providers/smartrecruiters.mjs rewrites the API's own `ref`
# into jobs.smartrecruiters.com/{company}/postings/{id}. The pattern used to read
# ([\w-]+)/(\d+), which cannot cross the slash before `postings`, so every URL the scan
# wrote for itself fell through to "no API for this host" while
# api.smartrecruiters.com/v1/companies/{company}/postings/{id} answered 200 for it.
SR_URL = (re.compile(OUTER_HOST + r"jobs\.smartrecruiters\.com/([\w-]+)/(?:postings/)?([\w-]+)"),
          re.compile(OUTER_HOST + r"careers\.smartrecruiters\.com/([\w-]+)/[^/]*/(?:postings/)?([\w-]+)"))


def smartrecruiters_ref(url):
    """(company, [posting id candidates]) for a SmartRecruiters URL, or None.

    The id is NOT assumed to be numeric. Today's are, but the public URL is also written
    {id}-{title-slug}, so the whole token is tried first and the part before the first
    dash second. Matching \\d+ instead would break the day SmartRecruiters issues an id
    with a letter in it, and splitting at the dash first would break a hyphenated one.
    """
    for pat in SR_URL:
        m = pat.search(url or "")
        if m:
            tok = m.group(2)
            return m.group(1), [tok] + ([tok.split("-")[0]] if "-" in tok else [])
    return None


def name_key(s):
    """A company name as a comparable token: lowercase, letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def host_keys(url):
    """Identity tokens for whoever owns `url`: its host labels, minus the generic ones.

    Returns nothing for an ATS host, because api.greenhouse.io identifies the vendor and
    not the employer, and treating it as identity matches every entry in the file.
    """
    h = re.search(r"https?://([^/]+)", url or "")
    if not h or ATS_HOST.search(h.group(1)):
        return set()
    labels = [l for l in h.group(1).lower().split(".") if l and l not in HOST_NOISE]
    keys = {name_key(l) for l in labels}
    keys.add(name_key("".join(labels)))   # unity3d.com and unity-3d.com are one company
    return {k for k in keys if len(k) > 2}


# The Workday careers_url shape portals.yml records, borrowed character for character from
# TENANT_URL in scripts/workday-sweep.py, which is the tool that established it.
WD_TENANT_URL = re.compile(
    r"https://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)")


def portals_index():
    """portals.yml as one record per entry. Parsed once, READ-ONLY.

    Same block split the Workday sweeps use, deliberately: portals.yml is User Layer and
    no resolver should need a YAML dependency to read a slug out of it. A missing file is
    a missing hint, never a hard failure.

    `keys` is the strict identity the Greenhouse lookup uses. `loose` adds the first word
    of the label, which the Workday lookup needs and Greenhouse must not have: the
    Blizzard entry is labelled "Blizzard Entertainment" and its only declared URL is the
    Microsoft/Xbox Workday tenant, an ATS host that host_keys() deliberately refuses to
    read as identity, so nothing on the strict side matches careers.blizzard.com at all.
    The two are kept apart rather than merged because a wrong Greenhouse slug costs one
    extra probe while a wrong Workday tenant can CLOSE a live req, so the looser key is
    only allowed where the caller also enforces a uniqueness check.
    """
    global _PORTALS
    if _PORTALS is not None:
        return _PORTALS
    try:
        text = open(portals_path(), encoding="utf-8",
                    errors="replace").read()
    except OSError:
        _PORTALS = []
        return _PORTALS
    # Built in full before it is published, so no caller (a second thread, or a later
    # call after a parse error) ever reads a partial list as the whole file.
    entries = []
    for block in re.split(r"\n  - name:", text)[1:]:
        label = block.split("\n")[0].strip()
        # Labels carry descriptive suffixes: "SentinelOne (AI Developer Experience /
        # enablement) [REMOTE-US]". find-ats.py's owns() learned this the hard way, where
        # reading the whole label made the suffix words part of the company name and
        # rejected a board with 131 live postings. Read only up to the first separator.
        # The em- and en-dash the labels separate with are written as \u escapes:
        # a literal em-dash may not appear in a file written for this repo, and
        # `re` reads the escape itself, so the class still matches the character.
        base = re.split(r"[(\[|/]|\s[-\u2014\u2013]\s", label)[0]
        keys = {name_key(base)} - {""}
        hosts = set()
        # Identity comes from the DECLARED urls only, not from any link in the notes: a
        # levels.fyi or news link in a note would otherwise make that host this company.
        for u in re.findall(r"^\s*(?:careers_url|api|url):\s*(\S+)", block, re.M):
            keys |= host_keys(u)
            h = (urllib.parse.urlsplit(u.strip("\"'")).hostname or "").lower()
            if h and host_keys(u):
                hosts.add(h)
        loose = set(keys)
        first = name_key(base.split()[0]) if base.split() else ""
        if len(first) > 2:
            loose.add(first)
        slugs = list(dict.fromkeys(a or b for a, b in GH_SLUG.findall(block) if a or b))
        wd = WD_TENANT_URL.search(block)
        entries.append(dict(
            label=label, base=base.strip(), keys=keys, loose=loose, slugs=slugs,
            # The exact company-owned hostnames the entry declares (an ATS host is never
            # one, by host_keys()), so a posting on that very host can be named.
            hosts=hosts,
            # Every ATS board slug the entry declares, lowercased, so a caller holding a
            # slug (eval-prep naming a packet's employer) can find the entry's label.
            boards={m.lower() for m in slugs + BOARD_SLUG.findall(block)},
            workday=(wd.group(1), wd.group(2), wd.group(3)) if wd else None,
            ashby=list(dict.fromkeys(ASHBY_ORG.findall(block)))))
    _PORTALS = entries
    return entries


def portal_boards(url):
    """Greenhouse board slugs portals.yml records for the company hosting `url`.

    The slug is NOT derivable from the hostname, and guessing it returns a confident wrong
    answer rather than an error. sentinelone.com serves its board under the slug
    `sentinellabs`, so every hostname guess 404s, and the 404 path then concluded "company
    no longer uses Greenhouse; inbox row is stale" and closed four live SentinelOne reqs.
    portals.yml had the real slug the whole time. Ask it before guessing.

    These are PREPENDED to the hostname guesses rather than replacing them, so a wrong
    match here costs one extra 404 probe and can never remove a candidate.
    """
    keys = host_keys(url)
    if not keys:
        return []
    out = []
    for e in portals_index():
        if keys & e["keys"]:
            out += e["slugs"]
    return list(dict.fromkeys(out))


def portal_ashby(url):
    """The ONE Ashby org portals.yml records for the company hosting `url`, or None.

    elevenlabs.io/careers/<uuid> is a company-hosted face of the Ashby board `elevenlabs`
    and carries the Ashby posting id in its path, but no adapter claimed the host, so the
    row read "no API for this host" for ever. Strict keys only and a unique match, as in
    portal_workday(); the caller still lets this route open a row and never close one.
    """
    keys = host_keys(url)
    if not keys:
        return None
    orgs = list(dict.fromkeys(o for e in portals_index() if keys & e["keys"] for o in e["ashby"]))
    return orgs[0] if len(orgs) == 1 else None


def portal_workday(url):
    """The ONE Workday tenant portals.yml records for the company hosting `url`, or None.

    careers.blizzard.com and careers.adobe.com are human front ends for Workday tenants:
    the first is xboxgaming/wd1/Blizzard_External_Careers, the second is
    adobe/wd5/external_experienced, and in both cases the requisition id sits in the URL
    path and resolves through the tenant's CXS search exactly like any other Workday req.
    Neither host has an adapter, so both dead-ended at "no API for this host" and their
    rows were never classified again.

    Returns None when NOTHING matches and, just as deliberately, when more than one tenant
    matches. A wrong tenant here is not a wasted request the way a wrong Greenhouse slug
    is: its search would run cleanly, find nothing, and retire a live requisition. Two
    tenants matching one host means the file cannot tell them apart, and a guess in the
    closing direction is the one this toolchain keeps paying for.
    """
    keys = host_keys(url)
    if not keys:
        return None
    hits = []
    for e in portals_index():
        if e["workday"] and keys & e["loose"]:
            hits.append((e["label"],) + e["workday"])
    if len(dict.fromkeys(h[1:] for h in hits)) != 1:
        return None
    return hits[0]


# The statuses where the server is STATING the posting is gone, rather than failing to
# hand it over. 410 Gone belongs beside 404 and was missing, which is not a hypothetical
# omission: careers.blizzard.com answers 410 for requisition R095439 and careers.adobe.com
# answers 410 for R134478, and both rows sat on the dashboard as unclassifiable, one of
# them carried at 4.1 for weeks, while their own servers were saying the postings had been
# removed. 410 is the stronger of the two statements, not the weaker: 404 means "no such
# resource here", 410 means "this resource existed and is permanently gone".
GONE = (404, 410)


def unresolved(st):
    """The liveness a non-200 status is actually evidence for: False on 404/410, else None.

    A 404 or a 410 from an endpoint that answered is a closure. Anything else is a failure
    to READ the posting, and a read that did not happen says nothing about whether the job
    is open. Six branches spelled this `live=(st != 404)`, which turns a timeout (0), a
    429, a 500 or a WAF's 403 into live=True, and a req certified live on a request that
    never completed goes on to be verified downstream as though someone had looked at it.
    The Greenhouse branch already drew the line correctly; this is that shape, shared.
    """
    return False if st in GONE else None


def gone_note(st):
    """The note that belongs beside unresolved(st).

    Written from the same constant so the verdict and the prose cannot disagree. Six
    branches spelled the note `"closed" if st == 404 else "not retrievable"` beside a
    liveness taken from unresolved(), so widening the closure set in one place alone
    would have returned live=False under the words "not retrievable".
    """
    return f"closed (HTTP {st})" if st in GONE else "not retrievable"


class _Unreadable:
    """Sentinel: a response arrived and could not be read. Never a posting."""
    __slots__ = ()

    def __repr__(self):
        return "<UNREADABLE>"


UNREADABLE = _Unreadable()


def _present(d, path):
    """Is `path` present and non-null in `d`? A dot walks INTO a nested object.

    The top-level check was not deep enough, and the hole is the same one `need` was
    added to close, one level down. Workday's posting record is nested:
    `{"jobPostingInfo": {}}` satisfies a top-level `jobPostingInfo` check, and the
    adapter then reads `bool(info.get("canApply"))` off an empty object and CLOSES a
    posting it never read. So an adapter that reads a nested field declares the nested
    field, `jobPostingInfo.canApply`, and the declaration mechanism walks it rather than
    each such adapter growing its own hand-written second look.

    Presence, not truth, all the way down: `canApply` false is a posting that was read
    and cannot be applied to, and `{"jobPostings": []}` is a search that ran. Only a
    missing key, an explicit null, or a non-object in the middle of the path is absent.
    """
    cur = d
    for part in path.split("."):
        if not isinstance(cur, dict):
            return False
        cur = cur.get(part)
        if cur is None:
            return False
    return True


def jload(body, want=dict, need=()):
    """Parse an ATS response body into JSON, or return UNREADABLE. Never raises.

    A 200 is not a promise of JSON. A WAF interstitial, a CDN error page, a login
    redirect and a truncated response all answer 200 with HTML or with half an object,
    and every direct adapter in resolve() called json.loads on that unguarded. The
    ValueError then escaped resolve() altogether, and the batch loop at the bottom of
    this file has no per-item handler, so ONE malformed response aborted the entire run
    before a single result printed. The cost is not the bad req, it is the three hundred
    good ones that were resolved and never written down.

    An unparseable 200 is an UNREADABLE RESPONSE: not live, not closed. That is the same
    line unresolved() draws for a non-200 and workday_reslug() draws for its search, and
    it is the rule this toolchain keeps having to restate, because a failure that reads
    as a verdict is the expensive kind. Prefer "not checked" over "nothing found".

    A scalar parses cleanly and is still not a posting record. `null`, a number or a bare
    quoted string would pass a try/except and then raise AttributeError on the .get()
    one line later, so the SHAPE is checked here rather than at eleven call sites. `want`
    is the shape the caller is about to use: every adapter here reads an object except
    Breezy, whose board is a bare array, and handing a list to code expecting .get() is
    the same crash by a slower route.

    `want` ALONE WAS NOT ENOUGH, and the hole it left is the exact failure this whole
    file keeps being fixed for. `want=dict` accepts any dict, so an HTTP 200 carrying
    `{}` or `{"error": "rate limited"}` from a WAF or a changed API reached the adapters
    intact, and they disagreed about what that meant: Lever, Greenhouse, Netflix and
    SmartRecruiters read it as `live=True`, while Workday (`canApply` absent -> False)
    and Workable (`state` absent -> not "published") read it as `live=False`. One
    unread response therefore both CERTIFIED and CLOSED postings depending on which
    branch it landed in, and neither answer had read a posting.

    So `need` names the fields that make this response a POSTING for the adapter about
    to read it: one declarative argument at each call site rather than eleven
    hand-written guards that drift. An item is a field name, a DOTTED PATH into a nested
    object, or a tuple of either of which at least one must be present (Netflix answers
    under `job`, under `data`, or at the top level). A field must be PRESENT and not
    null; it need not be truthy, because `{"jobPostings": []}` is a search that ran
    cleanly and found nothing, which is a real answer and not an unreadable one.

    The dotted form exists because a top-level name was not deep enough for a nested
    record: `{"jobPostingInfo": {}}` passed a top-level `jobPostingInfo` check and
    Workday then read `canApply` off an empty object and reported the unread response as
    CLOSED. An adapter that reads a nested field declares the nested field. See
    _present().

    A response that parses and lacks those fields is UNREADABLE: not live, not closed.
    """
    try:
        d = json.loads(body)
    except Exception:
        return UNREADABLE
    if not isinstance(d, want):
        return UNREADABLE
    if need and not isinstance(d, dict):
        return UNREADABLE
    for field in need:
        names = (field,) if isinstance(field, str) else tuple(field)
        if not any(_present(d, n) for n in names):
            return UNREADABLE
    return d


def unreadable(ats, st, what="the response body"):
    """The verdict for a response that arrived and could not be parsed.

    Shared so the eleven adapters cannot drift into eleven different answers, the way
    six branches once drifted into `live=(st != 404)` before unresolved() existed.
    """
    return dict(ats=ats, live=None, status=st,
                note=f"HTTP {st} but {what} did not parse as the JSON this adapter "
                     f"expects, so the posting was never read; liveness is unknown, "
                     f"neither live nor closed")


def board_absence(ats, read, *, total=None, need_total=False, min_board=1, **extra):
    """The verdict for a posting id that is NOT on a board of `read` postings.

    An absent id is evidence only when the board was READ CLEANLY. Every whole-board reader
    (Ashby's API and board page, Breezy, Atlassian, GitHub, and inbox-liveness.py's sweep)
    used to restate that with its own condition, so the rule lives here and they pass
    their counts. A read is not clean when it holds fewer than `min_board` postings (1 is
    an empty board, which is what a wrong slug also returns; Atlassian's one unpaged array
    sets a floor a whole board plausibly clears), when it holds fewer than the board's own
    stated `total`, or when the reader needs that total to know it reached the end
    (`need_total`) and the board stated none. `extra` lands in either verdict.
    """
    if read < min_board:
        why = (f"the board yielded no posting, which a wrong slug or an unparsed page also "
               f"does" if not read else f"a board of only {read} is too small to trust as "
               f"the whole board")
    elif total is None and need_total:
        why = f"the board stated no total, so {read} postings read may not be all of it"
    elif total is not None and read < total:
        why = f"only {read} of the {total} postings the board states were read"
    else:
        return dict(ats=ats, live=False, **extra,
                    note=f"absent from the full board ({read} postings read) = closed")
    return dict(ats=ats, live=None, **extra,
                note=f"{why}, so an absence from it is not evidence the posting is gone; "
                     f"liveness is unknown")


HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

# Atlassian's whole board is one array (351 postings on 2026-10-08). Below this, an
# absence from it is not evidence of a closure; see the Atlassian adapter in resolve().
ATLASSIAN_MIN_BOARD = 50

_BOARDS = {}
# One lock per board key, so concurrent callers (inbox-liveness and verify-report-urls run
# rows on a thread pool) download a board once: the second waits and reads the cache, or
# re-fetches if the first read was not kept, exactly as the next row would one at a time.
_BOARD_LOCKS = {}
_BOARD_LOCKS_GUARD = threading.Lock()


def board_fetch(url, parse=lambda body: body):
    """(status, parse(body)) for a whole-board endpoint, kept for the life of the process.

    The adapters that read a whole board (Greenhouse listing, Ashby API and board page,
    Breezy, GitHub, Atlassian) answer about ONE posting from a board of up to 2.4 MB, and
    verify-report-urls resolves every report, so a run re-downloaded the same board once
    per report (13 GitHub reports cost about 39 MB). The second value is None
    unless the status is 200 with a body. What is kept is the PARSED board, and only one
    the caller's own `parse` accepted, so a WAF page, a truncated body or a transient
    error is retried by the next row rather than reused by every row. Keyed on the fetch
    function as well, so a selftest's patched fetch never reads a board an earlier fetch
    filled. One URL has one parser, and callers treat the parsed board as read-only: it
    is shared.
    """
    key = (fetch, url)
    with _BOARD_LOCKS_GUARD:
        lock = _BOARD_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if key not in _BOARDS:
            st, body = fetch(url)
            got = parse(body) if st == 200 and body else None
            if not got or got is UNREADABLE:
                return st, got
            _BOARDS[key] = (st, got)
        return _BOARDS[key]


def fetch(url, timeout=25, accept=None):
    """(status, text). urllib first, curl as fallback: urllib fails at the TLS
    layer in some environments where curl against the same URL succeeds.

    `accept` overrides the default `Accept: application/json`, for a caller fetching a PAGE
    rather than an API.

    **A 405 is a statement about the REQUEST, not about the resource, so it is retried
    once with no custom headers at all.** Measured 2026-09-21 on
    careers-githubinc.icims.com: the spoofed Chrome User-Agent this file sends gets 405,
    and urllib's own default gets 200 with the posting. The Accept header was the first
    suspect and was innocent; varying one header at a time is what settled it. This
    matters because last_resort's entire verdict is the status code, so without the retry
    it reports a property of its own request as a property of the posting, and a whole ATS
    reads as permanently unknowable. The retry can only ever turn an unknown into an
    answer, and it costs one request on a path that had already failed.

    `-L` is on the curl command because urllib's default opener follows redirects and
    curl's default does not, so the fallback transport was answering a different question
    from the primary one. That matters most for the last-resort probe below, whose whole
    verdict is the status code: a careers front end that 301s to its own gone-page would
    read as 301 here and as 410 there, purely on which transport happened to run.

    `timeout` is a parameter rather than a constant because the probe is not fetching a
    posting, it is asking one question of a page that may be a heavy client-rendered
    shell. The curl and subprocess bounds are derived from it so the three cannot drift.
    """
    hdrs = {**HDRS, "Accept": accept} if accept else HDRS
    try:
        r = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(r, timeout=timeout, context=tls_context()) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        # See the docstring: 405 and 406 describe the request, so ask again as a plain
        # client before believing them.
        if e.code in (405, 406) and hdrs:
            try:
                bare = urllib.request.Request(url)
                with urllib.request.urlopen(bare, timeout=timeout, context=tls_context()) as resp:
                    return resp.status, resp.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e2:
                return e2.code, ""
            except Exception:
                pass
        return e.code, ""
    except Exception:
        pass
    def _curl(send_headers):
        cmd = ["curl", "-sL", "-w", "\n%{http_code}", "--max-time", str(timeout + 5)]
        if send_headers:
            for k, v in hdrs.items():
                cmd += ["-H", f"{k}: {v}"]
        out = subprocess.run(cmd + [url], capture_output=True, text=True,
                             encoding="utf-8", errors="replace",
                             timeout=timeout + 20).stdout
        body, _, code = (out or "").rpartition("\n")
        return int(code.strip() or 0), body

    try:
        st, body = _curl(True)
        # The SAME retry as the urllib path above, and leaving it off here was worse than
        # an omission: this branch is the one that runs when urllib fails at the TLS layer,
        # so on exactly the machines the fallback exists for, the documented iCIMS tenant
        # stayed unresolvable while a bare request returns the posting. Verified 2026-09-22:
        # curl's own default client gets 200 from that host.
        if st in (405, 406) and hdrs:
            st, body = _curl(False)
        return st, body
    except Exception:
        return 0, ""


def post(url, payload):
    """POST JSON. urllib first, curl fallback, same reasoning as fetch()."""
    body = json.dumps(payload).encode()
    try:
        r = urllib.request.Request(url, data=body, method="POST",
                                   headers={**HDRS, "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=25, context=tls_context()) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        pass
    import tempfile
    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    tmp.write(json.dumps(payload)); tmp.close()
    try:
        cmd = ["curl", "-s", "-w", "\n%{http_code}", "--max-time", "30",
               "-H", "Content-Type: application/json"]
        for k, v in HDRS.items():
            cmd += ["-H", f"{k}: {v}"]
        out = subprocess.run(cmd + ["-X", "POST", "-d", "@" + tmp.name, url],
                             capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=45).stdout
        b, _, code = out.rpartition("\n")
        return int(code.strip() or 0), b
    except Exception:
        return 0, ""
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def workday_reslug(tenant, wd, site, path):
    """Re-resolve a Workday job path that 403s. Returns (path, searched).

    Workday's CXS detail endpoint returns 403, not 404, when the job-path slug is
    stale, so a saved URL rots into an unreadable posting that is easy to mistake
    for a closure. The req id in the slug is stable though, so the tenant's own
    search endpoint can hand back the current canonical path. This is the NVIDIA
    liveness trick generalised to any tenant.

    `searched` is the half that was missing, and it is the half the caller needs.
    This used to return a bare None for two different things: the search ran cleanly and
    the req is genuinely gone from the index, AND the search never ran at all (non-200,
    timeout, curl fallback exhausted, unparseable JSON). The caller read every None as the
    first and answered "slug stale and req absent from tenant search = closed", so a
    transient CXS failure retired a live job. An absent id is evidence ONLY when the board
    was read cleanly, which is workday_search()'s whole contract; this only finds the id.
    With no id readable from the path there is nothing to search for, so nothing was
    checked.
    """
    rid = workday_req(path.split("?")[0])
    if not rid:
        return None, False
    return workday_search(cxs_base(tenant, wd, site), rid)


def clean(h):
    """HTML (escaped or not) to plain text.

    Order matters and used to be wrong. Greenhouse delivers the description as
    ESCAPED html ("&lt;p&gt;"), so stripping tags before unescaping found no tags to
    strip, and the unescape then turned the entities into real markup: every
    Greenhouse JD carried literal <p> and <li> through into the requirements excerpt
    and the lane-signal scan. Unescape first, then strip, and unescape once more for
    the entities (&amp;, &nbsp;) that only surface after the tags are gone.
    """
    s = h or ""
    for _ in range(2):                     # some payloads are escaped twice
        if "&lt;" not in s and "&amp;lt;" not in s:
            break
        s = html.unescape(s)
    s = TAG.sub(" ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


# A NAMED foreign prefix on a dollar figure, the body-text half of what FOREIGN_MONEY
# guards in a summary. AssemblyAI writes "USD Salary Range: $160,000 - $210,000 CAD Salary
# Range: C$225,000 - C$285,000", and PAY read each C$ figure as a lone US amount, which
# raised the band's top to $285K. A list of prefixes rather than "any letter before $",
# because that rule dropped "US$150,000" and turned "from$150,000 - $200,000" into a
# $200,000 band by losing its low end (Codex, 2026-10-18). Masked, not deleted, so a
# foreign figure can never join a US one into a range.
FOREIGN_DOLLAR = re.compile(r"\b(?:C|CA|CAD|A|AU|AUD|NZ|NZD|HK|HKD|S|SG|SGD|MX|MXN|R|NT)\$")


def mask_foreign(txt):
    """`txt` with US$ and USD$ written as "$" and every other lettered dollar masked."""
    return FOREIGN_DOLLAR.sub("¤", us_dollars(txt))


# What a dollar figure is FOR, when it is not pay. A body states other money beside its
# band: "$10,000 signing bonus", "$50,000 relocation", "a $1,250,000 equity grant",
# "raised $80,000,000", "our annual budget is $500,000". Read as pay, the first suppressed a
# structured band in prefer_structured() and the others became band endpoints in eval-prep
# (Codex, 2026-10-19).
#
# Two rules, and the order matters. A figure LABELLED as pay (a salary word just before it)
# is pay, whatever follows: cleaning HTML joins paragraphs, so "Salary $180,000 - $220,000"
# followed by a paragraph on stock grants read as a grant and the band vanished (round 2).
# Otherwise a purpose stated just BEFORE the figure, through a few linking words ("signing
# bonus of up to $50,000", "budget is $500,000"), disqualifies it; one stated just AFTER
# disqualifies only a lone figure, never a range, because "$150,000 - $200,000 plus bonus
# and equity" is a band.
_PURPOSE = (r"sign(?:ing|-on)(?:\s+bonus)?|relocation|stipend|allowance|reimburse\w*|"
            r"equity(?:\s+grant)?|rsus?|stock|grants?|bonus(?:es)?|budget|funding|raised|"
            r"valuation|revenue|run[- ]rate|tuition|referral|per\s+(?:month|week|day)|monthly")
_LINK = r"(?:\s+(?:of|up|to|is|are|was|were|worth|totall?ing|at|an?|the|our|its|over|about|approximately|:))"
# "RSU eligible", "bonus also available": the noun names something ELSE the role carries,
# not what the figure is, so it does not disqualify the figure (Codex round 3).
# Atomic, so "equity grant available" cannot backtrack to "equity" and then read "grant"
# as the thing after it, bypassing the exception (round 4).
_PURPOSE_AFTER = re.compile(rf"^\s*(?:in\s+|of\s+|one[- ]time\s+|annual\s+|cash\s+)?"
                            rf"(?>(?:{_PURPOSE})(?:\s+(?:grants?|package|award|pool|plan|program))?)\b"
                            r"(?!\s*(?:eligib|also\b|included|available|plan\b|program\b|opportunit))", re.I)
# "range" is a noun a purpose can take ("Bonus range: $30,000 - $50,000"), and it is NOT a
# pay label on its own: as one it shielded bonus and budget ranges from this test (round 4).
_PURPOSE_BEFORE = re.compile(rf"\b(?:{_PURPOSE})(?:\s+(?:assistance|package|support|benefit|program|"
                             rf"amount|award|pool|plan|range|target))?{_LINK}{{0,4}}\s*:?\s*$", re.I)
_PAY_LABEL = re.compile(r"\b(?:salary|salaries|pay|base|compensation|wages?|OTE|total cash|"
                        r"hiring range|pay range)\b[^.$]{0,40}$", re.I)
# PAY accepts "180,000 USD - 220,000 USD", so a range test has to as well (round 3).
_RANGE_SEP = re.compile(r"\d\s*(?:USD\s*)?(?:-|to|–|\u2014)\s*\$?\s*\d", re.I)


# A code that opens the NEXT label ("... $210,000 CAD Salary Range: C$225,000") belongs to
# what follows, not to this figure, so a label word after the code cancels the rule.
_FOREIGN_AFTER = re.compile(r"^\s*\(?(?:CAD|GBP|EUR|AUD|NZD|SGD|INR|JPY|CHF|MXN|BRL|HKD|SEK|NOK|DKK|PLN|ILS)\b"
                            r"(?!\s*(?:salary|pay|base|range|compensation|band|:))", re.I)


def pay_hits(txt):
    """[(figure, labelled)] for every pay figure in free text, in order.

    `labelled` says a salary word stands just before the figure. Callers that must choose
    between the body and a structured band use it: an unlabelled body figure is weaker
    evidence than an ATS field that says salary.
    """
    s = mask_foreign(txt)
    out = []
    for m in PAY.finditer(s):
        before = s[max(0, m.start() - 60):m.start()]
        # A purpose stated hard against the figure decides it, label or no label:
        # "Compensation includes a $20,000 signing bonus" is a bonus (round 3). A RANGE is
        # never disqualified by what follows it, which is what keeps a band alive when
        # cleaned HTML runs it into the next paragraph; a lone figure followed by its own
        # purpose noun is dropped, because a missing band is safer than a wrong one.
        labelled = bool(_PAY_LABEL.search(before))
        if _PURPOSE_BEFORE.search(before):
            continue
        # A currency CODE after the figure says what mask_foreign()'s prefix rule cannot:
        # One employer writes "$250,000 - $280,000 CAD", which read as a USD band and was
        # flagged clears-target on a Canadian req worth about US$180K-$205K (2026-11-09).
        if _FOREIGN_AFTER.search(s[m.end():m.end() + 30]):
            continue
        # What follows a figure is its purpose for a lone figure or an UNLABELLED range
        # ("We offer $30,000 - $50,000 signing bonus", round 3). A labelled range is a band
        # whatever follows, since cleaned HTML runs it into the next paragraph.
        if not (labelled and _RANGE_SEP.search(m.group(0))) and _PURPOSE_AFTER.search(s[m.end():m.end() + 30]):
            continue
        out.append((m.group(0), labelled))
    return out


def pays(txt):
    """Up to three distinct pay figures or bands, in order, from free text."""
    return list(dict.fromkeys(f for f, _ in pay_hits(txt)))[:3]



def _json_obj_at(s, start):
    """Brace-match a JSON object at or after `start`. Returns the parsed dict or None."""
    i = s.find("{", start)
    if i < 0:
        return None
    depth, instr, esc = 0, False, False
    for j in range(i, len(s)):
        ch = s[j]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
            continue
        if ch == '"':
            instr = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[i:j + 1])
                except Exception:
                    return None
    return None


def apple_jobs_data(page):
    """Pull Apple's jobsData object out of a detail page.

    Apple ships no usable public job API: /api/role/detail/{id} now 301s to
    apple.com/pagenotfound. The detail page instead carries the whole record inside a
    script block, escaped as a JS string, so it has to be unescaped before the braces
    can be matched.
    """
    m = re.search(r"<script[^>]*>((?:(?!</script>).)*?jobDetails(?:(?!</script>).)*)</script>",
                  page, re.S)
    if not m:
        return None
    un = (html.unescape(m.group(1)).replace('\\"', '"')
          .replace("\\u0026", "&").replace("\\/", "/"))
    k = re.search(r'"jobsData"\s*:', un)
    d = _json_obj_at(un, k.end()) if k else None
    return d if isinstance(d, dict) and d else None


def apple_route_status(page):
    """The status Apple's router recorded for the jobDetails route, or None.

    A retired Apple posting does not answer 404. It answers 200 with a client-rendered
    shell whose hydration data says, in Apple's own words, that the jobDetails route
    failed: `"errors":{"jobDetails":{"status":404,...,"__type":"RouteErrorResponse"}}`.
    Read without this, all seven retired Apple rows on 2026-10-25 came back "re-check
    the parser", while the one live row in the same batch parsed normally. Only the
    jobDetails route counts, so an error on some other route never closes a posting.
    """
    m = re.search(r"__staticRouterHydrationData\s*=\s*JSON\.parse\(\"(.*?)\"\);", page or "", re.S)
    if not m:
        return None
    un = m.group(1).replace('\\"', '"')
    e = re.search(r'"errors"\s*:\s*\{[^{}]*?"jobDetails"\s*:\s*\{\s*"status"\s*:\s*(\d{3})', un)
    return int(e.group(1)) if e else None


def k_band(summary):
    """A K-notation band rewritten in full dollars, so PAY can read it.

    Ashby states its band as "$200K - $260K" and the shared PAY pattern wants five
    consecutive digits, so a posting that names a band reached eval-prep as "no band
    posted; score comp on evidence" and the comp dimension was judged on nothing. The
    rewrite is mechanical, $200K is $200,000, and any other shape is left untouched
    rather than guessed at: a wrong band is worse than a missing one against a floor.

    A decimal thousand is still a thousand: Ramp writes "$211.4K - $290.6K", which the
    integer-only first version left untouched, so the whole band read as no band.
    """
    return re.sub(r"\$\s?(\d{2,4}(?:\.\d{1,2})?)[Kk]\b",
                  lambda m: "$" + format(round(float(m.group(1)) * 1000), ","), summary or "")


def band_pay(lo, hi, currency, interval):
    """One STRUCTURED pay band as (pay, summary). pay is a list like pays() returns.

    Shared by every adapter whose ATS publishes the band as data rather than prose (Lever
    salaryRange, Ashby compensation.summaryComponents), so the currency and interval rules
    below are written once.

    Only a USD figure is written in a form eval-prep's comp parser will read, because that
    parser reads `$` as dollars. A yearly band is written exactly as PAY would print it. An
    hourly one says "per hour", which is the spelling eval-prep's HOURLY rule annualises and
    which its annual rule cannot match (fewer than five digits). Every other interval, and
    any other currency, goes into the summary only and never into `pay`: "$20,000 per month"
    read as a yearly figure is the wrong-band-worse-than-none case k_band() already refuses.
    The interval is matched as a word inside the ATS's own spelling, which is
    "per-year-salary" and "per-hour-wage" on Lever and "1 YEAR" and "1 HOUR" on Ashby.
    """
    nums = [v for v in (lo, hi)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0]
    if not nums:
        return [], None
    lo, hi = min(nums), max(nums)
    cur = str(currency or "").strip().upper()
    interval = str(interval or "").strip().lower()
    span = lambda fmt: fmt(lo) if lo == hi else f"{fmt(lo)} - {fmt(hi)}"
    summary = f"{span(lambda v: format(v, ',.2f').removesuffix('.00'))} {cur or '(no currency)'} " \
              f"{interval or '(no interval)'}"
    if cur != "USD":
        return [], summary
    if "year" in interval:
        return [span(lambda v: "$" + format(round(v), ","))], summary
    if "hour" in interval:
        return [span(lambda v: f"${v:,.2f}") + " per hour"], summary
    return [], summary


def _band_figures(p):
    """The whole-dollar figures in one pay string, as a set of ints, for comparing bands."""
    out = set()
    for tok in re.findall(r"\$\s?([\d,]+(?:\.\d+)?)\s*([kK])?", p or ""):
        try:
            v = float(tok[0].replace(",", ""))
        except ValueError:
            continue
        out.add(int(round(v * (1000 if tok[1] else 1))))
    return out


def prefer_structured(body, structured, has_structured):
    """`pay` when an ATS publishes a structured band as well as a body.

    The structured band has been through band_pay(), which refuses a non-USD currency and
    labels or drops any interval that is not yearly; the body has not. Body-first let a
    Lever `salaryDescriptionPlain` reading "$35,000 - $40,000 per month" or "CAD $200,000 -
    $250,000" reach `pay` as an annual USD band whose structured twin had been correctly
    refused, and eval-prep disposed of the role on it (Codex, 2026-10-15). No structured
    band means the body alone, as before.

    Narrowed on purpose: when the structured band is a valid yearly USD band the body still
    comes first even if it disagrees, because a body usually prints the location-specific
    band and the basis words, and two pinned cases hold that. Only a structured band that
    was REFUSED (another currency, a monthly or other interval) or that is HOURLY overrules
    the body, since then the body's figures are in a unit the annual reader cannot see.
    """
    if not has_structured:
        return body
    if not structured:
        return []                       # refused: the posting's own data says not annual USD
    if any("per hour" in s for s in structured):
        return list(structured)         # hourly: the body's figures are not annual either
    return body or list(structured)


def lever_pay(sr):
    """Lever's structured `salaryRange` as (pay, summary), through band_pay().

    The postings API carries the band as data, `{min, max, currency, interval}`, and the
    adapter only ever read the description, so a posting that states its band in that field
    and nowhere in the body came back "no band": Arcadia's Principal Agent AI Platform req
    publishes $250,000 to $350,000 there and was prepped as comp-unknown on 2026-10-15.
    """
    if not isinstance(sr, dict):
        return [], None
    return band_pay(sr.get("min"), sr.get("max"), sr.get("currency"), sr.get("interval"))


def lever_body(d):
    """The whole of a Lever posting's text, as one plain string.

    Lever splits a posting across fields and the adapter read only `descriptionPlain`, which
    is the opening prose. The requirements live in `lists` (Arcadia's "What You'll Bring"),
    the pay-transparency paragraph in `salaryDescriptionPlain`, and the closing boilerplate
    in `additionalPlain`, so the requirements excerpt and eval-assist's gate scan (years,
    degree, clearance) read a posting with its requirements cut off. Every other adapter
    here reads a whole body. Of 1221 postings on twelve Lever boards on 2026-10-15, 131
    carried a salaryDescriptionPlain and none of them repeated it in descriptionPlain; 62
    state a figure, 53 call it base, and the nine that eval-prep's basis reader would call
    total are CaptivateIQ's "The OTE salary range for this role is ...", which genuinely is.
    """
    parts = [clean(d.get("descriptionPlain") or d.get("description") or "")]
    for l in d.get("lists") or []:
        if isinstance(l, dict):
            parts.append(clean(f"{l.get('text') or ''}: {l.get('content') or ''}").strip(": "))
    for k in ("salaryDescriptionPlain", "additionalPlain"):
        v = d.get(k)
        parts.append(clean(v) if isinstance(v, str) else "")
    out = []
    for p in parts:
        if p and not any(p in q for q in out):
            out.append(p)
    return " ".join(out)


# A dollar sign that is not US dollars: "CA$138K", "S$", "A$", "NZ$", "HK$", "MX$", "R$", or
# another currency symbol. k_band() reads any `$`, so without this an Ashby summary of
# "CA$138K - CA$189K" became "$138,000" and eval-prep scored a Canadian band as US pay.
# "US$" is the one lettered dollar that IS US dollars, and the letter rule read its "S$" as
# Singapore, so "US$200K - US$260K" yielded no band (Codex, PR 14). It is folded to a bare
# "$" by us_dollars() before this check; "AUS$" folds to "A$" and stays foreign.
FOREIGN_MONEY = re.compile(r"[A-Za-z]\$|[£€¥₹₩]")


def us_dollars(s):
    """`s` with every "US$" and "USD$" written as "$"."""
    return re.sub(r"USD?\$", "$", s or "")


def ashby_summary_pay(summary):
    """`pay` from an Ashby compensation SUMMARY string, under band_pay()'s rules.

    The board and detail pages publish only the summaries, never the structured
    components, so this is the page path's whole evidence and the API path's fallback.
    Measured on six live boards on 2026-10-15: "$197K - $246K" (yearly), "CA$138K -
    CA$189K" (Canadian), "$12.5K per month", and "$60.58 – $108.17 per hour", where the
    scrapeable summary is null and only the tier summary carries the rate. Same discipline
    as a structured band: another currency or a monthly, weekly or daily figure yields
    nothing, an hourly rate is kept LABELLED, and a summary that mentions hourly pay
    without stating a rate yields nothing rather than being read as a yearly band.
    """
    s = us_dollars(summary)
    if not s.strip() or FOREIGN_MONEY.search(s):
        return []
    if re.search(r"\bper (?:month|week|day)\b|\b(?:monthly|weekly|daily)\b", s, re.I):
        return []
    if re.search(r"\bhour(?:ly)?\b", s, re.I):
        # One or two decimals: "$60.5 - $70.5 per hour" is a rate too (Codex, PR 14).
        m = re.search(r"\$\s?\d{1,3}(?:\.\d{1,2})?(?:\s*[-–\u2014]\s*\$\s?\d{1,3}(?:\.\d{1,2})?)?"
                      r"\s*per hour", s, re.I)
        return [re.sub(r"\s*[–\u2014]\s*", " - ", m.group(0))] if m else []
    return pays(k_band(s))


def ashby_summaries(rec):
    """(text, summary) from an Ashby record's two compensation summaries.

    `text` is what `pay` is read from: the scrapeable summary, the plainer of the two, else
    the tier summary (the scrapeable one is null on OpenAI's hourly bands). `summary` is
    what comp_summary keeps: the TIER summary first, because only it carries "Offers
    Equity", and eval-prep reads comp_summary for the comp basis. One helper for the
    posting-API and detail-page paths, which had each picked their own and disagreed: the
    page path kept the plainer text, so an hourly band whose equity was stated only in the
    tier summary read as total and armed the floor gate (Codex P1, PR 14).
    """
    tier = rec.get("compensationTierSummary") or ""
    text = rec.get("scrapeableCompensationSalarySummary") or tier
    return text, (tier or text or None)


def ashby_pay(comp):
    """Ashby posting-API `compensation` as (pay, summary).

    The adapter requested `includeCompensation=true` and then never read the result, so
    every Ashby board that publishes its band only there (ElevenLabs, Ramp and OpenAI do, on
    most postings) reached eval-prep as no band. The structured Salary entries of
    `summaryComponents` carry `minValue`, `maxValue`, `currencyCode` and `interval`, so they
    go through band_pay(). Equity, bonus and commission entries are not a salary band and
    are skipped. Only when no Salary entry exists at all does the summary string speak, and
    then under ashby_summary_pay()'s rules: a Salary entry in CAD has already said this is
    not a USD band, and the summary must not be allowed to overrule it.
    """
    if not isinstance(comp, dict):
        return [], None
    pay, labels, salaried, extras = [], [], False, []
    for c in comp.get("summaryComponents") or []:
        if not isinstance(c, dict):
            continue
        if c.get("compensationType") == "Salary":
            salaried = True
            p, s = band_pay(c.get("minValue"), c.get("maxValue"),
                            c.get("currencyCode"), c.get("interval"))
            pay += p
            labels += [s] if s else []
            continue
        # An EquityPercentage, EquityCashValue, Bonus or Commission component is not a
        # band, but it IS the posting saying the salary is not the whole offer. With no
        # text summary it was dropped, and eval-prep then read a sub-floor hourly rate as
        # total and gated it (Codex P1, PR 14). Kept as words eval-prep's basis rule reads.
        t = str(c.get("compensationType") or "").lower()
        extras += [w for w in ("equity", "bonus", "commission") if w in t and w not in extras]
    text, summary = ashby_summaries(comp)
    if not salaried:
        pay = ashby_summary_pay(text)
    if salaried and not pay:
        pay, tier = ashby_us_tier(comp)
        summary = "; ".join(x for x in (tier, summary) if x) or summary
    summary = summary or "; ".join(labels) or ""
    unsaid = [w for w in extras if w not in summary.lower()]
    if unsaid:
        summary = "; ".join(x for x in (summary, "offers " + ", ".join(unsaid)) if x)
    summary = summary or None
    return list(dict.fromkeys(pay))[:3], summary


def _home_state_name():
    """The location policy's home state name ("California"), or None if it cannot load."""
    try:
        import _location
        return _location.load().home_name
    except Exception:
        return None


def ashby_us_tier(comp, home=None):
    """(pay, tier label) from Ashby's per-location `compensationTiers`, US dollars only.

    Cohere's headline band is Canadian ("CA$250K - CA$535K ... Multiple Ranges"), so the
    summary path rightly yielded nothing and every Cohere req reached eval-prep as no band,
    while the same posting's tiers carried "USA - California, New York and Washington:
    Base Salary $205K - $380K" and "USA - All Other States: $175K - $325K" (2026-10-18).
    The tier naming the location policy's home state wins; failing that a lone US tier;
    failing that every US tier, so the band spans them rather than inventing one.
    """
    home = home if home is not None else _home_state_name()
    tiers = []
    for t in (comp or {}).get("compensationTiers") or []:
        if not isinstance(t, dict):
            continue
        band, equity = [], False
        for c in t.get("components") or []:
            if not isinstance(c, dict):
                continue
            if c.get("compensationType") == "Salary":
                band += band_pay(c.get("minValue"), c.get("maxValue"),
                                 c.get("currencyCode"), c.get("interval"))[0]
            equity = equity or "equity" in str(c.get("compensationType") or "").lower()
        summ = str(t.get("tierSummary") or "")
        # Equity stated only as a tier COMPONENT still says the salary is not the whole
        # offer; dropped, a sub-floor hourly tier read as total and armed the gate (Codex).
        if equity and "equity" not in summ.lower():
            summ = "; ".join(x for x in (summ, "Offers Equity") if x)
        if band:
            tiers.append((str(t.get("title") or ""), band, summ))
    if home:
        named = [x for x in tiers if re.search(rf"\b{re.escape(home)}\b", x[0], re.I)]
        # A US dollar band is not US geography ("Canada - California team"): among the
        # tiers naming the home state, one that also names the US wins.
        us = [x for x in named if re.search(r"\b(?:USA?|United States)\b", x[0])]
        tiers = us or named or tiers
    if not tiers:
        return [], None
    pay = [p for _, band, _ in tiers for p in band]
    label = "; ".join(f"{title}: {summ}" if title else summ for title, _, summ in tiers)
    return list(dict.fromkeys(pay))[:3], label


def stated_employer(rec, *path):
    """The employer name an ATS record states about ITSELF, or None.

    eval-prep used to title-case a board slug or a hostname label when nothing better was
    on hand, which is how packets came out naming "Weedmaps77" and "Sonypicturesjobs"
    (issue #12). Where the record names its own employer that name is evidence and the
    slug is not, so the adapters that carry one return it as `company`: Greenhouse
    `company_name`, the Ashby page's `organization.name`, SmartRecruiters `company.name`,
    Rippling `companyName`. Lever's postings API has no such field, and neither has Gem's
    (its REST record and its public GraphQL posting both omit one). Workday's
    `hiringOrganization.name` is NOT one: NVIDIA's reads "2100 NVIDIA USA", a legal-entity
    code, so it is deliberately not read here.
    """
    v = rec
    for k in path:
        v = v.get(k) if isinstance(v, dict) else None
    v = v.strip() if isinstance(v, str) else ""
    return v or None


# Rippling's public job-board API (the same host providers/rippling.mjs polls for a whole
# board). The posting endpoint answers 404 for a posting it does not hold AND for a board
# slug that does not exist ("Job Board not found"), and this file's fetch() discards an
# error body, so the 404 alone cannot say which. See confirmed_absence().
RIPPLING_API = "https://api.rippling.com/platform/api/ats/v1/board"
RIPPLING_URL = re.compile(
    OUTER_HOST + r"ats\.rippling\.com/(?:[a-z]{2}-[A-Za-z]{2}/)?([\w.-]+)/jobs/"
    # Bounded, so "<uuid>garbage" is not read as the posting <uuid> (Codex, 2026-10-29).
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?=[/?#]|$)", re.I)
# Gem. The public job-board REST API mirrors Greenhouse's shape (job_posts, offices,
# content) and is what the board's own embed documentation points at. It carries no pay:
# Gem keeps the band in `compensationHtml`, which only the public GraphQL endpoint the
# board page itself calls returns (Nominal's "Mission Operations Engineer" states
# "$120,000 - $195,000 per year" there and nowhere in the REST content, measured
# 2026-10-29). So GraphQL is read for the band and the remote flags alone; it is never a
# liveness source, because it answers `oatsExternalJobPosting: null` with HTTP 200 for a
# retired posting and for a board that does not exist alike.
GEM_API = "https://api.gem.com/job_board/v0"
GEM_GQL = "https://jobs.gem.com/api/public/graphql"
GEM_GQL_QUERY = (
    "query ExternalJobPosting($boardId: String!, $extId: String!) {"
    " oatsExternalJobPosting(boardId: $boardId, extId: $extId) {"
    " extId compensationHtml locations { name isRemote } job { locationType } } }")
# The posting id is Gem's own token: base64url ("am9icG9zdDp7...", which decodes to
# "jobpost:...") on newer boards, a uuid on older ones. Case-sensitive, so never lowered.
GEM_URL = re.compile(OUTER_HOST + r"jobs\.gem\.com/([\w.-]+)/([\w-]{16,})(?=[/?#]|$)")


def confirmed_absence(ats, st, board_url, ident, pid, **extra):
    """The verdict when a posting endpoint did not answer 200, for a board-backed ATS.

    A 404 from the posting endpoint is NOT on its own a closure for Rippling or Gem: both
    answer 404 for a posting that is gone and for a board slug that does not exist, and
    fetch() keeps no error body to tell the two apart. So a 404 or 410 closes only when
    the BOARD agrees: its listing read cleanly, held postings (board_absence() refuses an
    empty or too-small read, which is also what a wrong slug returns), and this id is not
    among them. A board that lists the id while its posting endpoint says 404 is the two
    halves of one platform disagreeing, which settles nothing. Any other status is a
    failure to read and stays unknown, per unresolved().

    `ident(record)` returns a record's id in the same normal form as `pid`.
    """
    if st not in GONE:
        return dict(ats=ats, live=None, status=st, **extra,
                    note=f"posting endpoint answered HTTP {st}; not retrievable, so "
                         f"liveness is unknown")
    bst, board = board_fetch(board_url, lambda body: jload(body, want=list))
    if board is None:
        return dict(ats=ats, live=None, status=st, board_status=bst, **extra,
                    note=f"posting endpoint answered HTTP {st} and the board listing "
                         f"answered HTTP {bst}; a board slug that does not exist answers "
                         f"404 too, so this is not evidence the posting is gone; liveness "
                         f"is unknown")
    if board is UNREADABLE:
        return unreadable(ats, bst, "the board listing")
    # Every record must yield an id, or the listing was not fully understood: a malformed
    # row could BE this posting, and a partly-read board is not a full one (Codex,
    # 2026-10-29). Dropping the unparsed rows and counting the rest let
    # [other_posting, malformed_target] close the target.
    all_ids = [ident(j) if isinstance(j, dict) else None for j in board]
    if any(i in (None, "") for i in all_ids):
        return dict(ats=ats, live=None, status=st, board_status=bst, **extra,
                    note=f"posting endpoint answered HTTP {st}, but the board listing held "
                         f"records this reader could not identify, so absence from it is "
                         f"not evidence; liveness is unknown")
    ids = set(all_ids)
    if pid in ids:
        return dict(ats=ats, live=None, status=st, **extra,
                    note=f"posting endpoint answered HTTP {st} while the board still lists "
                         f"this id; the platform disagrees with itself, so liveness is "
                         f"unknown")
    got = board_absence(ats, len(ids), status=st, **extra)
    if got.get("live") is False:
        got["note"] = f"posting endpoint answered HTTP {st} and the id is " + got["note"]
    return got


ORACLE_HCM_URL = re.compile(
    OUTER_HOST + r"([\w-]+\.fa\.[\w-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[\w-]+/"
    r"(?:sites/[\w-]+/)?(?:job|requisitions/preview)/(\d+)(?:[/?#]|$)", re.I)


def oracle_hcm_record(it, **extra):
    """One Oracle Recruiting Cloud requisition as a resolver result.

    Every location field is folded in (primary, secondary, work and other work locations),
    the same secondary-location rule every adapter keeps. A posted end date in the past
    reads not-live; otherwise a record the external feed serves is live."""
    locs = [it.get("PrimaryLocation") or ""]
    for key in ("secondaryLocations", "workLocation", "otherWorkLocations"):
        for x in it.get(key) or []:
            if isinstance(x, dict):
                locs.append(x.get("Name") or x.get("LocationName") or x.get("TownOrCity") or "")
    locs = list(dict.fromkeys(l.strip() for l in locs if l and l.strip()))
    jd = clean(" ".join(it.get(k) or "" for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                     "ExternalQualificationsStr")))
    end = str(it.get("ExternalPostedEndDate") or "")[:10]
    live = not (end and end < datetime.date.today().isoformat())
    return dict(ats="oracle-hcm", live=live, title=it.get("Title"), location=" | ".join(locs),
                pay=pays(jd), jd=jd, remote_txt=says_remote(*locs, jd), **extra)


def rippling_pay(ranges, locs):
    """Rippling `payRangeDetails` as (pay, summary, has_band), each range through band_pay().

    Rippling states one range PER LOCATION ({rangeStart, rangeEnd, currency, frequency,
    location}; frequency is YEAR, HOUR, MONTH, WEEK, DAY or QUADRENNIUM, read from the
    board page's own i18n strings). Ranges are never merged, since a span across locations
    is nobody's offer. One distinct band is the posting's band. Several are narrowed to
    those whose `location` EQUALS one of the posting's own work locations, the same
    equality rule as the Greenhouse band fields, and if that does not leave exactly one,
    `pay` is empty and every range is kept in the summary for a person to read.
    """
    rows = [r for r in (ranges or []) if isinstance(r, dict)]
    if not rows:
        return [], None, False
    want = {str(l).strip().lower() for l in locs}
    parts, cands = [], []
    for r in rows:
        p, s = band_pay(r.get("rangeStart"), r.get("rangeEnd"), r.get("currency"),
                        r.get("frequency"))
        place = str(r.get("location") or "").strip()
        if s:
            parts.append(f"{s} ({place})" if place else s)
            cands.append((place.lower(), tuple(p)))
    if not cands:
        return [], None, False
    bands = {b for _, b in cands}
    if len(bands) > 1:
        bands = {b for place, b in cands if place in want}
    pay = list(next(iter(bands))) if len(bands) == 1 else []
    return pay, "; ".join(parts), True


def rippling_record(d, slug, **extra):
    """One Rippling posting record (the job-board API's detail answer) as a result."""
    desc = d.get("description")
    raw = (" ".join(str(desc.get(k) or "") for k in ("company", "role"))
           if isinstance(desc, dict) else str(desc or ""))
    txt = clean(raw)
    # workLocations is the posting's whole list, and the board listing's single
    # `workLocation` is one row of it; read both, labels or plain strings, so a remote
    # entry is never dropped the way Ashby's secondaryLocations once were.
    places = list(d.get("workLocations") or []) + [d.get("workLocation")]
    locs = []
    for L in places:
        s = L if isinstance(L, str) else (
            (L.get("label") or L.get("name") or L.get("id")) if isinstance(L, dict) else None)
        if isinstance(s, str) and s.strip():
            locs.append(s.strip())
    locs = list(dict.fromkeys(locs))
    r_pay, r_summary, has_band = rippling_pay(d.get("payRangeDetails"), locs)
    return dict(ats="rippling", live=True, title=d.get("name"), org=slug,
                company=(stated_employer(d, "companyName")
                         or stated_employer(d, "board", "companyName")),
                location=" | ".join(locs) or None, jd=txt,
                pay=prefer_structured(pays(txt), r_pay, has_band),
                comp_summary=r_summary, remote_txt=says_remote(*locs), **extra)


def gem_record(d, board, gql=None, **extra):
    """One Gem posting (the REST job_posts record) as a result; `gql` is the GraphQL posting.

    Locations: the REST `location.name` is one place ("New York, United States") while
    `offices[]` lists every one ("Los Angeles, CA" among six on Nominal's evals req), the
    Greenhouse shape again, so offices are read and come FIRST, being the spelling the
    location gate reads best. A place already named by city is not repeated. Remote lives
    in `location_type` ("remote", beside "hybrid" and "in_office") and, per location, in
    GraphQL `isRemote`; either adds a Remote entry the gate can see.

    Pay: GraphQL `compensationHtml` is the posting's stated band and outranks the body.
    One figure there is the band; several are kept in the summary and not merged.
    """
    gql = gql if isinstance(gql, dict) else {}
    txt = clean(d.get("content") or d.get("content_plain") or "")
    names = []
    for o in d.get("offices") or []:
        if isinstance(o, dict):
            names.append(o.get("name") or (o.get("location") or {}).get("name"))
    gql_locs = [l for l in (gql.get("locations") or []) if isinstance(l, dict)]
    names += [l.get("name") for l in gql_locs]
    names.append((d.get("location") or {}).get("name"))
    locs, seen = [], set()
    for n in names:
        if not isinstance(n, str) or not n.strip():
            continue
        city = n.split(",")[0].strip().lower()
        if city not in seen:
            seen.add(city)
            locs.append(n.strip())
    ltype = str(d.get("location_type") or (gql.get("job") or {}).get("locationType")
                or "").strip().lower() or None
    remote = ltype == "remote" or any(l.get("isRemote") is True for l in gql_locs)
    if remote and not says_remote(*locs):
        locs.append("Remote")
    comp = clean(gql.get("compensationHtml") or "")
    figs = pays(comp)
    pay = figs if len(figs) == 1 else ([] if figs else pays(txt))
    return dict(ats="gem", live=True, title=d.get("title"), org=board,
                location=" | ".join(locs) or None, jd=txt, pay=pay,
                comp_summary=comp or None, workplace=ltype,
                req_id=d.get("requisition_id") or None,
                remote_txt=remote or says_remote(*locs), **extra)


def ashby_from_page(page_html, org, jid):
    """One Ashby posting read out of a page's window.__appData, or None.

    Ashby's posting API is OPT-IN per organisation. An org that never switched it on
    answers 404 for ever while its board is perfectly live, and from outside those two
    states look identical. Whatnot is the worked example: 132 postings behind a 404, and
    this resolver dead-ended on it with "board not retrievable", which blocks eval-prep
    from ever building a packet for the org. find-ats.py and providers/ashby.mjs both
    already fall back to the page; this is the same fallback for a single posting.

    The detail page carries the record itself, which is strictly more than the posting
    API returns: descriptionHtml, the secondary locations and a compensation summary.
    """
    data = _ashby_embed.extract_appdata(page_html)
    p = (data or {}).get("posting") if isinstance(data, dict) else None
    if not isinstance(p, dict) or not p.get("title"):
        return None
    if jid and str(p.get("id", "")).lower() != jid.lower():
        return None
    # The detail page spells its secondary locations as plain strings in
    # secondaryLocationNames; the board page spells the same thing as secondaryLocations
    # objects. Read both, for the reason every adapter in this file has to: the location
    # the candidate can actually reach is regularly the secondary one, and dropping it fails the
    # gate closed and in silence.
    locs = [p.get("locationName") or p.get("location") or ""]
    for s in (list(p.get("secondaryLocationNames") or [])
              + list(p.get("secondaryLocations") or [])):
        locs.append(s if isinstance(s, str)
                    else (s or {}).get("locationName") or (s or {}).get("location") or "")
    locs = [l for l in dict.fromkeys(locs) if l]
    txt = clean(p.get("descriptionHtml") or p.get("descriptionPlain") or "")
    # The scrapeable summary is the plainer of the two: "$200K - $260K" against
    # "$200K <en-dash> $260K <bullet> Offers Equity". The plainer is read through
    # ashby_summary_pay() for `pay`, because the JD frequently states no band at all; the
    # tier summary is what comp_summary keeps (see ashby_summaries()). The page has no
    # structured components, so the summary's own currency and interval words are the
    # only discipline available.
    comp, summary = ashby_summaries(p)
    work = str(p.get("workplaceType") or "")
    return dict(ats="ashby", live=True, title=p.get("title"), org=org,
                company=stated_employer(data, "organization", "name"),
                location=" | ".join(locs), jd=txt,
                # A summary carrying figures is a structured band; "Offers Equity" alone is not.
                pay=prefer_structured(pays(txt), ashby_summary_pay(comp), bool(_band_figures(comp))),
                comp_summary=summary,
                embedded=True, listed=bool(p.get("isListed", True)),
                remote_txt=says_remote(work, *locs))


# A metadata field that states SALARY, by its name or its own words. A bonus, a budget or a
# relocation figure carries a dollar amount too, and is not a band.
_META_SALARY = re.compile(r"\b(?:salary|salaries|pay|compensation|wages?|location range|hiring range)\b", re.I)


def greenhouse_meta_pay(meta, loc):
    """(pay, comp_summary) from Greenhouse custom fields, for a body that states no band.

    Riot publishes its band only as metadata: "Location Range 1" = "(Los Angeles Only)
    Base salary range between $229,200.00 - $319,500.00 USD + incentive compensation +
    equity", so every Riot req reached eval-prep as no band (2026-10-19). Only fields that
    say salary count (Codex: a bonus or budget field would otherwise BE the band). Several
    ranges are never merged, because eval-prep spans every figure it is given and a span
    across two locations describes no one's offer: one range is taken when it is the only
    one or the only one naming a place in this posting's location; otherwise the fields
    go to comp_summary for a human and `pay` stays empty. The field NAME is kept in the
    summary, since a location qualifier may live only there.
    """
    fields = [(k, v) for k, v in meta.items() if pays(v) and (_META_SALARY.search(k) or _META_SALARY.search(v))]
    if not fields:
        return [], None
    # One field can hold several ranges ("Los Angeles $150K - $180K; New York $200K -
    # $250K"), so the unit of choice is a SEGMENT, never a field: choosing a field and taking
    # all of its figures merged the two (Codex round 2).
    # Segments end at ; | and newlines, and at a comma that opens another labelled band
    # ("Los Angeles $150K - $180K, New York $200K - $250K", round 3).
    segs = [(k, s.strip()) for k, v in fields
            # A comma ends a band only when it comes right after one (a figure, a K or a
            # USD), so the comma inside "Los Angeles, CA: $X" no longer splits the place
            # from its band (round 5).
            for s in re.split(r"[;|\n]|(?:(?<=\d)|(?<=[Kk])|(?<=USD)),(?=\s*[A-Za-z(])", v) if pays(s)]
    summary = "; ".join(f"{k}: {v}" for k, v in fields)
    # Never merge: a segment that still carries two figures is not one band.
    segs = [(k, s) for k, s in segs if len(pays(s)) == 1]
    # A band is this posting's only when its own text names the posting's CITY, as whole
    # words. Four rounds of review each broke the cleverer version (substrings let "York,
    # PA" claim New York; state equivalence let "(San Francisco, CA)" claim a Los Angeles
    # posting; aliases like NYC and SF never resolved), so states, codes and aliases no
    # longer count at all. What this misses ("California: $X" for Los Angeles) is left
    # unread for a person, which is the safe direction: a missing band is judged on
    # evidence, a wrong one is believed.
    # The match is a place phrase EQUAL to the city's words: containment let "York" claim
    # "New York" even as whole words.
    cities = {frozenset(re.findall(r"[a-z][a-z'-]*", c)) for c in _posting_cities(loc)}
    quals = [(k, s, _qualifier(k, s)) for k, s in segs]
    here = [(k, s) for k, s, q in quals if any(ph in cities for ph in q)]
    if len(here) == 1:
        k, s = here[0]
        return pays(s), f"{k}: {s}"
    # A lone segment counts only if it names no place at all: "Salary London" or "(Seattle
    # Only)" on a posting elsewhere is somebody else's band.
    if not here and len(quals) == 1 and not quals[0][2]:
        k, s, _ = quals[0]
        return pays(s), f"{k}: {s}"
    return [], summary


# Words that describe a pay field rather than name a place. Anything else capitalised in a
# pay segment, or left in a field's name, is read as a place qualifier.
_PAY_VOCAB = {
    "salary", "salaries", "pay", "range", "ranges", "location", "base", "compensation", "annual",
    "annually", "us", "usd", "hiring", "band", "transparency", "the", "for", "and", "of", "in",
    "only", "between", "plus", "per", "year", "yearly", "hour", "hourly", "target", "total",
    "cash", "incentive", "equity", "bonus", "benefits", "this", "role", "position", "is",
    "expected", "starting", "minimum", "maximum", "min", "max", "to", "a", "an", "at", "with",
    "offers", "eligible", "level", "tier", "zone", "geo", "geographic", "market",
    "estimated", "estimate", "approximately", "approx", "around", "about", "up", "from",
    "range's", "ranges", "posted", "starting", "typical", "typically", "will", "be", "are",
}
_PLACEISH = {"remote", "hybrid", "onsite", "on-site", "united", "states", "usa"}


def _posting_cities(loc):
    """The city of each location option a posting names, lowercase: the first comma piece
    of every "|" option, less the words that are not places ("Remote", "United States")."""
    out = []
    for opt in (loc or "").split("|"):
        c = re.sub(r"\s+", " ", opt.split(",")[0]).strip().lower()
        if c and c not in _PLACEISH and c not in ("united states", "us", "usa", "remote"):
            out.append(c)
    return out


def _qualifier(field, segment):
    """The places a pay field or segment names for itself, as a list of word sets (phrases).

    Read only from the places a qualifier is written, never from capitalisation, which
    made "Estimated" a place and missed a lowercase "seattle:" (round 3): the field's name,
    a parenthesised note ("(Los Angeles Only)"), a label ending in a colon just before the
    figure ("New York: $200,000"), and a "for X" / "in X" just after it. Less pay
    vocabulary. An empty list means the band names no place, so it is unqualified.
    """
    word = r"[A-Za-z][A-Za-z'-]*"
    parts = [field]
    parts += [m.group(1) for m in re.finditer(r"\(\s*([^)]*?)\s*\)", segment)]
    # The words leading a segment up to its first figure: "New York: $200,000",
    # "Los Angeles $150,000 - ...", "Estimated $180,000" (vocabulary, so no place).
    lead = re.match(r"\s*([A-Za-z][A-Za-z .,'-]{0,40}?)\s*:?\s*(?=\$|\d)", segment)
    if lead:
        parts.append(lead.group(1))
    for m in PAY.finditer(segment):
        t = re.match(r"\s*(?:USD\s*)?(?:for|in)\s+((?:[A-Za-z][A-Za-z'-]*\s?){1,4})", segment[m.end():], re.I)
        if t:
            parts.append(t.group(1))
    # Returned as PHRASES, one per place named: "California and New York" names two
    # places and either can be this posting's, while "New York" is one place whose words
    # must all match (round 4: a flat word set rejected the first and could not tell the
    # second from "York, PA").
    phrases = []
    for p in parts:
        for chunk in re.split(r",|/|&|\band\b|\bor\b", p, flags=re.I):
            ws = {w.lower() for w in re.findall(word, chunk)}
            ws = {w for w in ws if w not in _PAY_VOCAB and w not in _PLACEISH and len(w) > 1}
            if ws:
                phrases.append(frozenset(ws))
    return phrases


def posted_iso(v):
    """An ATS's own posting date as YYYY-MM-DD, or None.

    Each ATS states when a posting went up in its own field and shape: Greenhouse
    `first_published` (ISO with offset), Ashby `publishedAt` (ISO), Lever `createdAt`
    (epoch milliseconds), Workday `jobPostingInfo.startDate` (a bare date),
    SmartRecruiters `releasedDate`, schema.org `datePosted`. Greenhouse `updated_at` is
    NOT one: any edit moves it. A value that is none of these shapes yields None, never
    a guess, so the dashboard falls back to the date the posting was first seen.
    """
    if isinstance(v, bool) or v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        import datetime as _dt
        try:
            secs = v / 1000 if v > 1e11 else v
            return _dt.datetime.fromtimestamp(secs, _dt.timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", str(v))
    return m.group(1) if m else None


def greenhouse_record(d, board, **extra):
    """One Greenhouse posting record as a resolver result.

    Shared because the DISCOVERED-BOARD fallback inside resolve() did not share it. A
    company hosting Greenhouse on its own domain sometimes only resolves after the board
    slug is recovered from the page, and that path built its own result out of
    location.name alone: no offices[], no "careers page remote eligible" metadata. So a
    req whose location reads a bare "United States" while offices[] names "Los Angeles,
    CA" and the remote metadata says Yes came back as a non-remote country string, and
    eval-prep's gate then hard-failed it as outside the commute ceiling.

    That is the TOO STRICT direction of the location gate, and under a hard
    no-relocation constraint it is the expensive one: a reachable role is discarded with
    no error, no warning and no row, so nothing downstream can recover it. Two code
    paths reading one API is how the omission survived, so now there is one path. This
    is the same secondary-locations rule every other adapter here already keeps (Ashby
    secondaryLocations, Lever categories.allLocations, Workday additionalLocations,
    Breezy is_remote), and Greenhouse spells it offices[] plus metadata.
    """
    txt = clean(d.get("content", ""))
    # location.name is often a placeholder ("BLANK,BLANK,Multiple Locations")
    # while the REAL sites sit in offices[] and remote eligibility sits in
    # metadata. Reading only location.name left a whole cluster of Epic reqs
    # unresolvable and parked for a human lookup that the API could answer.
    loc = (d.get("location") or {}).get("name", "") or ""
    offices = [o.get("location") or o.get("name") or ""
               for o in (d.get("offices") or [])]
    offices = [o for o in offices if o]
    if offices and re.search(r"multiple locations|BLANK|\d+ locations", loc, re.I):
        loc = " | ".join(dict.fromkeys(offices))
    elif offices:
        # A location string can be real and still carry no commute information.
        # Crexi posts location "United States" with offices[] naming "Playa Vista,
        # California", which is INSIDE the commute ceiling; folding only on placeholder
        # strings meant the gate saw a bare country, failed it as "US, outside the
        # commute ceiling", and discarded an LA role in silence. Append any office
        # the location does not already name. Fourth ATS with this shape, after
        # Ashby secondaryLocations, Lever allLocations and Workday
        # additionalLocations.
        extra_locs = [o for o in dict.fromkeys(offices)
                      if o.split(",")[0].strip().lower() not in loc.lower()]
        if extra_locs:
            loc = " | ".join([loc] + extra_locs) if loc else " | ".join(extra_locs)
    meta = {str(x.get("name", "")).lower(): str(x.get("value", ""))
            for x in (d.get("metadata") or [])}
    remote_meta = meta.get("careers page remote eligible", "")
    if remote_meta.strip().lower() in ("yes", "true"):
        loc = (loc + " | Remote").strip(" |")
    # The body's band wins when the body LABELS it as pay. An unlabelled body figure ("our
    # annual budget is $500,000") is weaker evidence than a custom field that says salary,
    # and taking it whenever it existed hid the field's real band (Codex round 2).
    hits = pay_hits(txt)
    meta_pay, meta_summary = ([], None) if any(lab for _, lab in hits) else greenhouse_meta_pay(meta, loc)
    body_pay = list(dict.fromkeys(f for f, _ in hits))[:3]
    return dict(ats="greenhouse", live=True, title=d.get("title"),
                location=loc, jd=txt, offices=offices, org=board,
                company=stated_employer(d, "company_name"),
                remote_eligible=remote_meta or None,
                pay=meta_pay or body_pay,
                comp_summary=meta_summary,
                remote_txt=(remote_meta.strip().lower() in ("yes", "true")
                            if remote_meta else
                            says_remote(txt)),
                posted=posted_iso(d.get("first_published")),
                updated=posted_iso(d.get("updated_at")),
                **extra)


def workday_record(info, **extra):
    """One Workday CXS posting record as a resolver result.

    Shared for the same reason greenhouse_record() is: the direct path and the re-slugged
    path had each written this out, and a THIRD caller is now added for the human careers
    front ends (careers.blizzard.com, careers.adobe.com) that resolve through a tenant
    recorded in portals.yml. Three hand-written copies of "fold additionalLocations in and
    read bool(canApply)" is three chances for one of them to quietly stop folding, and
    dropping a secondary location fails the gate CLOSED, with no error and no row.
    """
    locs = [l for l in [info.get("location", "")] +
            (info.get("additionalLocations") or []) if l]
    jd = clean(info.get("jobDescription", ""))
    return dict(ats="workday", live=bool(info.get("canApply")), title=info.get("title"),
                location=" | ".join(locs), pay=pays(jd), jd=jd,
                remote_txt=says_remote(*locs),
                posted=posted_iso(info.get("startDate")),
                **extra)


def cxs_base(tenant, wd, site):
    """The CXS API root for one Workday (tenant, data centre, site).

    `tenant` is the HOSTNAME label. A hostname cannot carry an underscore, so Workday
    writes a tenant's underscores as hyphens there, while the CXS path wants the tenant's
    real name: A10 Networks is host `osv-a10networks` and tenant `osv_a10networks`, and
    the hyphenated path answers HTTP 422 for every request (2026-10-28), which read as
    "not retrievable" for the whole tenant.
    """
    return f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant.replace('-', '_')}/{site}"


def cxs_record(st, body, what, **extra):
    """One fetched CXS detail response as a verdict.

    `need` names the NESTED field the verdict is taken from, because the verdict is
    bool(canApply): a WAF's `{}` at HTTP 200 used to CLOSE the posting, and
    `{"jobPostingInfo": {}}` satisfied a top-level check and then closed a posting nobody
    had read.
    """
    if st != 200 or not body:
        return dict(ats="workday", live=None, status=st,
                    note=f"{what}: the CXS detail request answered HTTP {st}, so the "
                         f"posting was not read; liveness unknown, not closed")
    d = jload(body, need=("jobPostingInfo.canApply",))
    if d is UNREADABLE:
        return unreadable("workday", st, what)
    return workday_record(d.get("jobPostingInfo", {}) or {}, **extra)


def workday_detail(base, ep, what, **extra):
    """Fetch one CXS detail path under `base` and turn it into a verdict."""
    return cxs_record(*fetch(f"{base}/{ep}"), what, **extra)


def workday_search(base, rid, send=None):
    """Find requisition `rid` in the Workday tenant at `base`. Returns (path, searched).

    `path` is the posting's externalPath without its leading slash, or None. `searched` is
    True only when the tenant's result set was read to its END cleanly, which is the one
    condition under which an absent id is evidence of a closure. The three callers
    (workday_reslug, workday_by_req and nvidia-liveness) each used to walk the search
    themselves, and two of them closed live reqs in ways the third had already fixed.

    `send` is a post()-shaped transport, (url, payload) -> (status, text). nvidia-liveness
    passes its own, which retries the rate limits NVIDIA's search hands out.

    The asymmetry is the same one every board reader in this toolchain keeps: a non-200,
    an empty body or an unparseable one all hand the question back, because a search that
    did not run would otherwise retire a live requisition on an empty hand.

    A FULL FIRST PAGE IS NOT A CLEAN ABSENCE, and that is the same rule one step further
    out. `searchText` is a fuzzy query, not a lookup: a tenant is free to rank a partial
    match above the exact requisition, so reading twenty results and closing on the id not
    being among them retires a live row whenever the board returns twenty-one. This walks
    the result set until it ENDS, and hands the question back if it does not end within the
    bound. `total` is latched from the FIRST page only, per the CrowdStrike trap recorded
    in CLAUDE.md, where a tenant answers 436 at offset 0 and 0 at every offset after.

    Ids are compared CANONICALLY, never as substrings. `rid in externalPath` accepts
    R185011 while resolving R13733 and then returns that other requisition as this one; it
    also misses R-13733 against R13733, which is the same req spelled two ways. Both sides
    are read by workday_req(), so a bare Disney number is read on both sides as well.
    """
    send = send or post
    want = canon_req(rid)
    # The requested id must be one the reader below can read off a path. If it is not, no
    # posting can ever match it, and a walk that could not have found it would report a
    # clean absence and close the row.
    if not rid or canon_req(workday_req("_" + rid) or "") != want:
        return None, False
    seen, total, blind = 0, None, False
    for page in range(WD_SEARCH_PAGES):
        st, body = send(base + "/jobs",
                        {"appliedFacets": {}, "limit": WD_SEARCH_LIMIT,
                         "offset": page * WD_SEARCH_LIMIT, "searchText": rid})
        # `jobPostings: []` is a search that RAN and found nothing, which is the answer
        # this closes on; a 200 with no jobPostings key at all never searched.
        d = jload(body, need=("jobPostings",)) if st == 200 and body else UNREADABLE
        if d is UNREADABLE:
            return None, False
        posts = d.get("jobPostings") or []
        for p in posts:
            ep = (p.get("externalPath") or "").lstrip("/") if isinstance(p, dict) else ""
            if not ep:
                # A result served with no path could be THIS requisition (NVIDIA serves a
                # few that way transiently). It counts toward `total`, so letting it pass
                # as a non-match made an unread entry part of a clean absence.
                blind = True
                continue
            got = workday_req(ep)
            if got and canon_req(got) == want:
                return ep, True
        seen += len(posts)
        if page == 0:
            total = d.get("total") if isinstance(d.get("total"), int) else None
        if total is not None and seen >= total:
            return None, not blind
        if len(posts) < WD_SEARCH_LIMIT:
            # The stream ended. With no total that is the end of the results; short of a
            # stated total, the two halves of one response disagree, and a disagreement is
            # not an absence.
            return None, total is None and not blind
    return None, False


def workday_by_req(entry, rid):
    """Resolve a requisition through a portals.yml Workday tenant, or None to hand back.

    This is workday_reslug()'s evidence rule applied to a host that has no adapter at all.
    careers.blizzard.com/global/en/job/R095439/... is the human face of the xboxgaming
    tenant and carries the req id in its path, so the tenant's own CXS search can answer
    the question the front end cannot. Returning None means nothing was read HERE, and the
    caller falls through to the status probe rather than to a verdict.
    """
    label, tenant, wd, site = entry
    base = cxs_base(tenant, wd, site)
    ep, searched = workday_search(base, rid)
    if ep:
        return workday_detail(base, ep, "the CXS detail response for " + rid,
                              org=label, front_end=True, req_id=rid)
    if not searched:
        return None
    return dict(ats="workday", live=False, status=200, org=label, front_end=True,
                req_id=rid,
                note=f"{rid} absent from a clean, complete search of the {tenant}/{site} "
                     f"tenant recorded in portals.yml for this host = closed")


def last_resort(url):
    """The verdict for a host with no adapter: CLOSED or unknown, never live.

    Hosts with no adapter used to end at "no API for this host" for ever. That is honest
    and it was also a dead end, because nothing else ever looked at those rows again: on
    2026-09-20 seven dashboard rows were unclassifiable this way and three of them were
    permanently gone, one carried at 4.1 for weeks.

    THE ASYMMETRY IS THE WHOLE POINT AND MUST NOT BE RELAXED. 404 and 410 are the server
    stating the posting is not there, which is a real answer. ANY other status, 200 very
    much included, stays unknown. A 200 proves nothing here: these are client-rendered
    careers shells that serve the same 200 for a retired requisition as for a live one,
    which is precisely why they have no adapter and why a status probe is all that is
    left. Four of those seven rows answered 200 and their true state is still unknown.

    A tool that can only ever retire, never promote, is safe in the direction that
    matters: promoting a dead row wastes an application, retiring a live one hides work.
    A network failure or a timeout returns 0 from fetch() and is therefore unknown, which
    is the same rule, since nothing was read.
    """
    # HTML_ACCEPT because this is a PAGE, not an API. See fetch(), which also retries a
    # 405 bare, since this function reports the status as the verdict.
    st, body = fetch(url, timeout=12, accept=HTML_ACCEPT)
    # Before falling back to the status, ask whether the page SAYS anything. A schema.org
    # JobPosting with a past `validThrough` is the employer's own machine-readable
    # statement that the position is no longer open, which is real evidence where a status
    # of 200 is none at all. Same closing-direction-only rule as the rest of this function.
    expired = jsonld_expired(body, url)
    if expired:
        return dict(status=st, **expired)
    if st in GONE:
        return dict(ats="unsupported", live=False, status=st,
                    note=f"no API for this host; the posting URL itself answers HTTP {st}, "
                         f"which is the server stating the posting is gone")
    # The page's JobPosting can still DESCRIBE the req (title, places, band, body) so it
    # can be judged. Liveness stays unknown: see jsonld_describe().
    described = jsonld_describe(body, url) if st == 200 else None
    if described:
        return dict(ats="jsonld", live=None, status=st, **described,
                    note="no API for this host; title, location, pay and body read from the "
                         "page's own schema.org JobPosting, which describes the posting but "
                         "cannot show it is still open, so liveness is unknown")
    return dict(ats="unsupported", live=None, status=st,
                note=f"no API for this host; the posting URL answers HTTP {st}, which is "
                     f"not evidence either way (a client-rendered careers shell serves "
                     f"200 for a retired req), so liveness is unknown")


# A schema.org JobPosting embedded in a page. The `+` in the MIME type is frequently
# HTML-ESCAPED, which is how the first version of this missed Built In entirely: its tag
# reads `type="application/ld&#x2B;json"`. Unescape before matching, never pattern-match the
# raw attribute.
LD_BLOCK = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                      re.S | re.I)


def jsonld_postings(page_html):
    """Every schema.org JobPosting object embedded in a page, walked out of @graph."""
    out = []
    for raw in LD_BLOCK.findall(html.unescape(page_html or "")):
        try:
            data = json.loads(raw.strip())
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                if node.get("@type") == "JobPosting":
                    out.append(node)
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    return out


# Query parameters that describe the VISIT rather than the posting. Everything else is
# treated as identity. The asymmetry is deliberate: a key missing from this list makes the
# comparison STRICTER and declines a match, which costs a closure, while a key wrongly on
# it makes the comparison looser, which costs a live row. A list that falls behind should
# fail in the direction that is only expensive, not the one that is destructive.
VISIT_PARAMS = re.compile(
    r"^(utm_\w+|source|src|ref|referrer|referer|lang|locale|language|domain|mobile|trk|"
    r"gh_src|sid|session|campaign|medium|from|redirect|in_iframe|width|height)$", re.I)


def _same_posting(a, b):
    """Do two posting URLs address the same thing? Host, path, and identity query params.

    The query cannot simply be discarded. On a page whose posting identity lives there,
    `/jobs?id=live` and `/jobs?id=dead` would compare equal, and an expired neighbour could
    then close a live row through last_resort and inbox-liveness --mark. It cannot simply
    be kept either, because the requested URL routinely carries tracking parameters the
    canonical record in the page does not.
    """
    def key(u):
        # The FRAGMENT is captured too. On a hash-routed careers site the fragment is the
        # posting identity, so `/#/jobs/live` and `/#/jobs/dead` were comparing equal.
        # verify-report-urls already treats a fragment-only URL as posting-specific, and
        # this matcher discarding it was a contradiction introduced in the same commit.
        m = re.search(r"https?://(?:www\.)?([^/?#]+)([^?#]*)(?:\?([^#]*))?(?:#(.*))?",
                      (u or "").strip(), re.I)
        if not m:
            return None
        params = tuple(sorted(
            p for p in (m.group(3) or "").split("&")
            if p and not VISIT_PARAMS.match(p.split("=")[0])))
        # Host folded, PATH NOT. A hostname is case-insensitive and a path is not, so
        # `/jobs/ABC` and `/jobs/abc` are two resources; folding them let an expired
        # neighbour close the requested row. It errs the right way too: a host that does
        # serve its paths case-insensitively now produces a declined match rather than an
        # invented one.
        return (m.group(1).lower(), m.group(2).rstrip("/"), params, m.group(4) or "")
    ka, kb = key(a), key(b)
    return bool(ka) and ka == kb


def ld_identity(j, url):
    """True if this JobPosting IS the requested one, False if it names a DIFFERENT one,
    None if the record carries nothing that could tell.

    A page can embed several JobPosting objects: the one being viewed, plus the "related
    roles" rail beside it. Reading any expired one as the answer closes the requested URL
    on a stale neighbour, and inbox-liveness --mark consumes that verdict, so a live row
    would be retired on someone else's dead job. Match before believing.
    """
    for key in ("url", "@id"):
        v = j.get(key)
        if isinstance(v, str) and v.strip():
            return _same_posting(v, url)
    ident = j.get("identifier")
    if isinstance(ident, dict):
        val = str(ident.get("value") or "").strip()
        # Built In carries no url and no @id, only identifier {name, value}, and the value
        # IS the numeric id in the path. Bounded so 8534252 cannot match inside 19083663.
        #
        # Returns a BOOLEAN, like the url branch above. A non-empty identifier that does
        # not appear in the url is evidence of a DIFFERENT posting, not an absence of
        # evidence, and falling through to None let the single-posting rule treat such a
        # record as anonymous and trust its expired date. A page keeping one stale record
        # for another job could close this row on it.
        if val:
            return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(val)}(?![A-Za-z0-9])",
                                  url or ""))
    return None


def _ld_matched(postings, url):
    """The JobPosting records that may speak for `url`: those whose identity matches it, or
    the page's single record when it carries no identity at all. Shared by the closing
    reader and the describing one, so the two can never disagree about which record is
    this posting."""
    matched = [j for j in postings if ld_identity(j, url) is True]
    if not matched and len(postings) == 1 and ld_identity(postings[0], url) is None:
        matched = postings
    return matched


def _ld_places(j):
    """A JobPosting's places as location options, remote stated where the record says so."""
    out = []
    locs = j.get("jobLocation") or []
    for loc in (locs if isinstance(locs, list) else [locs]):
        a = loc.get("address") if isinstance(loc, dict) else None
        if isinstance(a, dict):
            country = a.get("addressCountry")
            country = country.get("name") if isinstance(country, dict) else country
            parts = [a.get("addressLocality"), a.get("addressRegion"), country]
            place = ", ".join(str(p).strip() for p in parts if isinstance(p, str) and p.strip())
            if place:
                out.append(place)
    remote = str(j.get("jobLocationType") or "").upper() == "TELECOMMUTE"
    if remote:
        reqs = j.get("applicantLocationRequirements") or []
        names = [(r.get("name") if isinstance(r, dict) else r) for r in
                 (reqs if isinstance(reqs, list) else [reqs])]
        names = [str(n).strip() for n in names if n and str(n).strip()]
        if names:
            # The applicant restriction IS where a remote hire may live. An office address
            # beside it is where the company sits, not an alternative eligible place, so it
            # must not be offered as one: an LA office with applicants restricted to Germany
            # would otherwise pass a California gate (Codex, PR 5 round 5).
            return [f"{n} - Remote" for n in names], remote
        out.append("Remote")
    return out, remote


def _ld_pay(j):
    """The record's baseSalary as one posted figure, or [].

    Read as schema.org defines it (Codex, 2026-10-30): a currency other than USD is not a
    dollar band, a MONTH, WEEK or DAY unit is not annual, and a single `value` is a figure.
    A missing unit is read as annual only when the figure is annual-sized, since a bare
    40 is an hourly rate and a bare 40,000 a monthly one nowhere near as often."""
    s = j.get("baseSalary")
    if not isinstance(s, dict):
        return []
    cur = str(s.get("currency") or "").strip().upper()
    if cur and cur != "USD":
        return []
    v = s.get("value")
    if isinstance(v, (int, float, str)):
        v = {"value": v}
    if not isinstance(v, dict):
        return []
    lo, hi = v.get("minValue"), v.get("maxValue")
    if lo in (None, "") and hi in (None, ""):
        lo = v.get("value")
    raw_unit = str(v.get("unitText") or s.get("unitText") or "").strip().upper()
    try:
        lo = float(lo) if lo not in (None, "") else None
        hi = float(hi) if hi not in (None, "") else None
    except (TypeError, ValueError):
        return []
    if lo is None and hi is None:
        return []
    if raw_unit in ("MONTH", "WEEK", "DAY"):
        return []
    unit = raw_unit or ("YEAR" if max(x for x in (lo, hi) if x is not None) >= 30_000 else "")
    if unit not in ("YEAR", "HOUR"):
        return []
    fmt = lambda x: f"${x:,.2f}" if unit == "HOUR" else f"${x:,.0f}"
    band = " - ".join(fmt(x) for x in (lo, hi) if x is not None)
    return [band + (" per hour" if unit == "HOUR" else "")]


def jsonld_describe(page_html, url=None):
    """What the page's own schema.org JobPosting says about THIS posting, or None.

    DESCRIBES, NEVER CERTIFIES. Phenom, Next.js and custom careers sites embed a full JobPosting while
    the resolver had no adapter for them, so their packets came out untitled with no body,
    no place and no band, and the req could not be judged at all. The record is enough to
    judge one. It is NOT enough to call the posting open: a stale block left on a page after
    the req closed is the failure jsonld_expired() is written against, so the caller keeps
    `live` unknown and this returns no liveness of its own.

    Only a record that may speak for the url counts (the same identity rule as the closing
    reader), and two matched records with different titles describe nothing.
    """
    postings = jsonld_postings(page_html)
    matched = _ld_matched(postings, url)
    # DESCRIBING ONLY: a page's lone record whose IDENTIFIER is spelled differently from the
    # url (`R-100002` on `.../ACMEUSR100002EXTERNALENUS/...`, or a uuid on a
    # slug url) still describes it when every word of its title is in the url's path. Never
    # when the record states a url or @id of its own: that is positive evidence it is a
    # DIFFERENT posting, and a title match must not override it (Codex, 2026-10-30). The
    # closing reader never takes this, since a wrong match there retires a live row.
    lone = postings[0] if len(postings) == 1 else None
    if not matched and lone is not None and not any(
            isinstance(lone.get(k), str) and lone.get(k).strip() for k in ("url", "@id")):
        words = set(re.findall(r"[a-z0-9]+", str(lone.get("title") or "").lower()))
        path = set(re.findall(r"[a-z0-9]+", urllib.parse.urlsplit(url or "").path.lower()))
        if words and words <= path:
            matched = postings
    # Records that agree on the title can still disagree on the place or the pay, and those
    # drive gates; taking the first made the verdict depend on DOM order (Codex). Matched
    # records must agree on all three or the page describes nothing.
    if not matched or len({(str(j.get("title") or "").strip(), tuple(_ld_places(j)[0]),
                            tuple(_ld_pay(j))) for j in matched}) != 1:
        return None
    j = matched[0]
    title = str(j.get("title") or "").strip()
    if not title:
        return None
    places, remote = _ld_places(j)
    jd = clean(str(j.get("description") or ""))
    org = j.get("hiringOrganization")
    company = org.get("name") if isinstance(org, dict) else (org if isinstance(org, str) else None)
    company = company.strip() if isinstance(company, str) and company.strip() else None
    # The stated employer is often the corporate PARENT, not the hiring studio: a studio's
    # posting states its parent company's name, the
    # Workday legal-entity trap again. It names the packet only when the url's own host
    # names it too (careers.acme.com for Acme); otherwise a person does.
    if company and not any(name_key(company) in k for k in host_keys(url or "")):
        company = None
    # A structured salary wins only as a RANGE. A baseSalary can carry the low end
    # alone while the body states "$186,500.00 - 252,300.00 USD Annual", and
    # the lone figure became a zero-width band at the bottom of the real one.
    ld_pay = _ld_pay(j)
    pay = ld_pay if any(" - " in f for f in ld_pay) else (pays(jd) or ld_pay)
    # baseSalary is BASE by definition. Without saying so, a silent hourly band read as
    # total in comp_verdict and armed the floor gate (Codex, 2026-10-30).
    summary = f"Base salary: {pay[0]}" if pay and pay == ld_pay else None
    return dict(title=title, location=" | ".join(places), jd=jd,
                posted=posted_iso(j.get("datePosted")),
                pay=pay, comp_summary=summary,
                company=company,
                remote_txt=remote or says_remote(*places))


def jsonld_expired(page_html, url=None, today=None):
    """The expired JobPosting on a page, or None. PURE: the caller supplies the body.

    Pure because the only caller already has the page in hand. An earlier version fetched
    it again, which meant every adapterless row paid for two downloads of the same URL and
    the tests had to mock a transport to exercise a rule about parsing.

    CLOSING DIRECTION ONLY, and the asymmetry is deliberate for the same reason
    last_resort's is. `validThrough` is the employer's own machine-readable statement of
    the date after which the position is no longer open, so a date in the past is real
    evidence. The converse is not: a stale JobPosting block left on a page after the req
    closed is exactly the failure this whole file keeps designing against, and a generic
    page is the weakest place to take that risk. So a future date, a missing date or an
    unparseable one all return None and let the caller carry on to its own last resort.

    Found by hand-working the last two unsettled inbox rows on 2026-09-21: Built In's
    listing of a Luma AI role published `validThrough 2026-06-29`, nearly three months
    past, while every status-based probe could only ever say 200 and shrug.
    """
    postings = jsonld_postings(page_html)
    if not postings:
        return None
    # Only records that ARE the requested posting may speak for it. A record that names a
    # different URL is excluded outright; one that carries no identity at all is usable
    # only when it is the page's single JobPosting, because then there is nothing it could
    # be confused with. Anything else is an ambiguous page, and an ambiguous page settles
    # nothing. Without this a "related roles" rail could retire a live row.
    matched = _ld_matched(postings, url)
    now = today or datetime.date.today().isoformat()
    dated = []
    for j in matched:
        through = j.get("validThrough")
        if not isinstance(through, str):
            continue
        stamp = re.match(r"(\d{4}-\d{2}-\d{2})", through.strip())
        if stamp:
            dated.append((stamp.group(1), j))
    expired = [(d, j) for d, j in dated if d < now]
    current = [d for d, _ in dated if d >= now]
    # CONTRADICTION SETTLES NOTHING. A page can carry two records that both pass the
    # identity test above and disagree: a stale copy left by a CMS or an aggregator's
    # cached duplicate beside the live one. Reading the first expired record and closing
    # on it makes the verdict depend on DOM order, and the direction it fails in is the
    # expensive one, because `inbox-liveness.py --mark` retires what this calls closed.
    # An employer stating a future validThrough on the same posting is exactly as much
    # its own machine-readable statement as the past one, so the two cancel and the
    # caller falls through to its own last resort. Same rule as jload()'s: one unread
    # answer must never be able to both certify and close a row.
    if not expired or current:
        return None
    day, j = expired[0]
    return dict(ats="jsonld", live=False, title=j.get("title"),
                note=f"the page's own schema.org JobPosting gives validThrough "
                     f"{day}, which is past; that is the employer "
                     f"stating the position is no longer open")


def google_record(page, jid, st=200):
    """The resolver record for Google careers job `jid` from its page's `ds:0` block.

    The block is either the posting, an array whose first element is the job id, or an
    error envelope `[code, null, [details]]`. Only code 5 (NOT_FOUND) closes; any other
    shape, an id that is not the one asked for, or a block that will not parse is unknown,
    because a page that changed shape is not evidence about the posting.
    """
    unknown = lambda note: dict(ats="google", live=None, status=st, note=note)
    try:
        i = page.index("key: 'ds:0'")
        d, _ = json.JSONDecoder().raw_decode(page, page.index("data:", i) + len("data:"))
    except ValueError:
        return unknown("no readable ds:0 block on the page")
    if isinstance(d, list) and d and isinstance(d[0], int):
        if d[0] == 5:
            return dict(ats="google", live=False, status=st,
                        note="the careers API answered NOT_FOUND for this id")
        return unknown(f"careers API error code {d[0]}")
    try:
        rec = d[0]
        if str(rec[0]) != jid:
            return unknown(f"the page's job record is {rec[0]}, not {jid}")
        part = lambda k: (rec[k][1] if isinstance(rec[k], list) and len(rec[k]) > 1 else "") or ""
        jd = clean(" ".join(part(k) for k in (10, 3, 4)))
        locs = [L[0] for L in (rec[9] or []) if isinstance(L, list) and L and L[0]]
    except (IndexError, TypeError, KeyError):
        return unknown("ds:0 record not in the known shape")
    return dict(ats="google", live=True, title=rec[1], org="google",
                location=" | ".join(dict.fromkeys(locs)) or None, jd=jd, pay=pays(jd),
                remote_txt=says_remote(*locs))


def board_owns_host(listing, url):
    """Does this Greenhouse board's own listing link back to the host `url` came from?

    The question that has to be answered before an INFERRED Greenhouse claim is allowed
    to close a row. "A board by this name exists" is not enough, because board names are
    a flat global namespace and two companies can want the same word. A board that really
    belongs to the company says so in its own data: every posting carries an
    `absolute_url`, and a company-hosted board points those at the company's own site.

    Measured 2026-09-20, and the separation is total rather than marginal:

        board        jobs   absolute_url hosts
        disney          2   job-boards.greenhouse.io (0 back to disneycareers.com)
        riotgames     155   www.riotgames.com        (155 of 155)
        airbnb        168   careers.airbnb.com       (168 of 168)
        coinbase      217   www.coinbase.com         (217 of 217)
        samsara       273   www.samsara.com          (273 of 273)

    So the impostor is rejected and all four real boards keep their pruning power,
    including Airbnb, Coinbase and Samsara, which portals.yml does not record. That is
    why this and not a portals.yml lookup: no curation, no list to fall behind the code,
    and it works the first time a host is seen.

    host_keys() does the comparison because it already returns NOTHING for an ATS host,
    which is exactly the disney case: its postings live on job-boards.greenhouse.io, so
    there is no employer identity there to match against.

    Costs no extra request. The caller has already fetched this listing to ask whether
    the board exists at all, and used to discard the body.
    """
    keys = host_keys(url)
    if not keys:
        return False
    try:
        d = json.loads(listing or "")
    except (ValueError, TypeError):
        return False
    jobs = d.get("jobs") if isinstance(d, dict) else None
    if not isinstance(jobs, list):
        return False
    for j in jobs[:200]:
        if isinstance(j, dict) and keys & host_keys(j.get("absolute_url") or ""):
            return True
    return False


def greenhouse_claim(u, allow_inference):
    """Greenhouse's answer for `u`, or None when this pass declines to claim the URL.

    resolve() calls this TWICE, and the difference between the two calls is the point.
    The first pass (`allow_inference=False`) handles the two shapes in which the COMPANY
    itself declared Greenhouse: a greenhouse.io URL, and its own `?gh_jid=` parameter.
    The second pass runs LAST, after every host-specific adapter and after the portals.yml
    Workday lookup, and only there is the resolver allowed to GUESS that a long number in
    a URL path is a Greenhouse job id.

    Splitting them fixes an ordering bug, not a missing case. The guess used to run FIRST,
    ahead of Ashby, Lever, Netflix, Apple, SmartRecruiters, Workable, Breezy and the rest,
    so the only thing keeping it off their URLs was a hand-maintained regex of hosts it
    must not claim. A blacklist that guards a guess is a list that falls behind the code
    without saying so, and it had: `jobs.nvidia.com` is recorded in portals.yml as the
    NVIDIA Workday tenant and was answered "company no longer uses Greenhouse", because
    the guess reached it 350 lines before the lookup that knew better. Running the guess
    last makes that list an optimisation rather than the guarantee.
    """
    # Anchored to the HOST. These two patterns used to be searched against the whole URL,
    # so any address carrying a greenhouse.io link inside a parameter (a redirect target,
    # a tracking `?next=https://boards.greenhouse.io/acme/jobs/1194374`) was read as a
    # direct Greenhouse posting and handed the highest confidence level in this function,
    # the one that closes a row on a 404 with no further questions asked.
    # The OUTER url again: host and path only. The gh_jid branch below keeps the
    # whole url on purpose, because the query is the one place a Greenhouse job id
    # legitimately lives.
    ou = u.split("?")[0].split("#")[0]
    hm = re.search(r"https?://([^/?#]+)", u)
    host = hm.group(1).lower() if hm else ""
    m = None
    # A LABEL boundary, not a suffix. `notgreenhouse.io` ends with "greenhouse.io" and
    # would otherwise be handed the one confidence level in this function that closes a row
    # on a 404 with no further questions. Anchoring to the host was the previous round's
    # fix; this is the same rule one level finer.
    if host == "greenhouse.io" or host.endswith(".greenhouse.io"):
        m = re.search(OUTER_HOST + r"[\w.-]*greenhouse\.io/(?:embed/job_app\?for=)?"
                      r"([\w-]+)/jobs/(\d+)", ou) \
            or re.search(OUTER_HOST + r"(?:job-boards|boards)\.greenhouse\.io/"
                         r"([\w-]+)/jobs/(\d+)", ou)
    boards = []
    # Did the company DECLARE this a Greenhouse job id, or did we infer it from a bare
    # number in a path? That distinction, and not the status code, is what decides
    # whether a 404 is allowed to close a row further down.
    id_declared = True
    if m:
        boards = [m.group(1)]
        jid = m.group(2)
    else:
        # A company hosting Greenhouse on its own domain keeps gh_jid but drops the
        # board slug from the path (databricks.com/company/careers/...?gh_jid=123).
        # The board slug is almost always the bare host label, so try that, plus a
        # couple of common spellings, before giving up.
        g = re.search(r"[?&]gh_jid=(\d+)", u)
        # Other ATSes also put long numeric ids in the path. This list used to be the
        # ONLY thing keeping the guess off their URLs; now that the guess runs last it
        # mostly just saves requests. It still earns its place for an AGGREGATOR whose
        # own Greenhouse board exists (Built In), where the corroboration test below
        # would pass on a company that is not the one the URL is about.
        if not g and allow_inference and not re.search(
                r"(smartrecruiters|myworkdayjobs|ashbyhq|lever\.co|"
                r"jobs\.apple\.com|eightfold|workable|jobvite|"
                r"jobs\.netflix\.net|jobs\.gem\.com|builtin|"
                r"amazon\.jobs|successfactors|lionsgate)", u, re.I):
            # Company-hosted Greenhouse without the gh_jid query param. Riot, Airbnb,
            # Coinbase, Samsara and others put the Greenhouse job id straight in the
            # path (/job/8372403/, /positions/6631030/, /roles/7552544). Greenhouse
            # ids are long, so a 7+ digit segment is a safe signal; shorter numbers
            # are page indexes and would generate noise.
            g = re.search(r"/(?:job|jobs|positions?|roles?|opening|work-with-us)/(\d{7,})",
                          ou) \
                or re.search(r"/(\d{9,})(?:/|$)", ou)
            if g:
                # Inferred, never declared. The number is equally consistent with a
                # Radancy, Eightfold or Avature id, so nothing downstream may treat a
                # 404 from it as evidence about the posting.
                id_declared = False
        if g and host:
            jid = g.group(1)
            # Take every host label that is not a generic prefix or a TLD. A host
            # like careers.roblox.com must yield "roblox", not "careers", and
            # unity.com must still yield "unity". Trying several beats guessing one.
            labels = [l for l in host.split(".") if l and l not in HOST_NOISE]
            cands = []
            for l in labels:
                cands += [l, l.replace("-", "")]
                # pinterestcareers.com -> the board is "pinterest". The generic
                # word is glued onto the company name rather than being its own
                # host label, so splitting on dots alone never finds it.
                for suf in ("careers", "career", "jobs", "job", "hiring", "hr"):
                    if l.endswith(suf) and len(l) > len(suf) + 2:
                        cands.append(l[: -len(suf)])
            # Ask portals.yml BEFORE trusting any of those guesses. It already records
            # the real slug for the companies the scan polls, and the real slug is
            # routinely nothing like the domain: sentinelone.com is `sentinellabs`,
            # and every guess above 404s. That 404 used to be reported as "company no
            # longer uses Greenhouse" and closed four live SentinelOne reqs.
            boards = list(dict.fromkeys(portal_boards(u) + cands))
    if boards:
        st, body = 0, ""
        # WHICH board gave WHICH answer. The closure below used to read the status of the
        # LAST board tried against the existence of the FIRST board that answered, and
        # those need not be the same board. A correct board timing out at 503 while a
        # wrong candidate 404s and the correct board's listing answers 200 produced a
        # confident closure assembled from three unrelated requests.
        job_status = {}
        for board in boards:
            st, body = fetch(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}")
            job_status[board] = st
            if st == 200 and body:
                break
        if st == 200 and body:
            d = jload(body, need=("title",))
            if d is UNREADABLE:
                return unreadable("greenhouse", st, "the board API response")
            if not id_declared:
                # Finding SOMETHING is not the same as finding this posting. When both
                # the slug and the id were ours, make the record's own canonical address
                # agree with the URL we were asked about. Only a positive disagreement
                # counts: a record that points back at the ATS host names the vendor and
                # not an employer, and rejecting that would throw away a live verdict to
                # avoid a collision nothing has shown.
                back = host_keys(d.get("absolute_url") or "")
                if back and not (back & host_keys(u)):
                    return None
            return greenhouse_record(d, board)
        # A 404 here is ambiguous when the board slug was GUESSED from the host: it
        # means either the job closed or the guess was wrong. Distinguish by asking
        # whether the board itself exists. Same failure mode as a Workday 403, and
        # a false closure is the expensive direction of the error.
        #
        # 410 joins it rather than falling through to "not retrievable" below. The
        # ambiguity is a property of the GUESS, not of the status: a wrong slug and a
        # closed job are equally capable of producing either code, so a 410 needs the
        # same board-exists disambiguation before it is allowed to close a row.
        if st in GONE:
            guessed = not m
            if guessed:
                good, listing = None, ""
                for b in boards:
                    bst, blist = board_fetch(f"https://boards-api.greenhouse.io/v1/boards/{b}/jobs")
                    if bst == 200:
                        good, listing = b, blist or ""
                        break
                if not good:
                    # Last resort: ask the posting page which board it embeds.
                    pst, phtml = fetch(u)
                    disc = discover_board(phtml)
                    if disc and disc not in boards:
                        st2, body2 = fetch(f"https://boards-api.greenhouse.io/v1/boards/{disc}/jobs/{jid}")
                        if st2 == 200 and body2:
                            dd = jload(body2, need=("title",))
                            if dd is UNREADABLE:
                                return unreadable("greenhouse", st2,
                                                  f"the discovered board {disc}")
                            # Same builder as the direct path above. This branch used to
                            # read location.name alone, so a req whose reachable site sat
                            # in offices[] or whose remote metadata said Yes was returned
                            # as a bare country and hard-failed by the location gate.
                            return greenhouse_record(dd, disc, discovered_board=disc)
                    if not id_declared:
                        # Everything about this claim was inferred: the board slug from
                        # the hostname, the id from a number in the path. Nothing has
                        # corroborated either, so there is no basis for ANY verdict here,
                        # least of all `stale_ats`, which is the pruning one. Decline and
                        # let last_resort ask the posting page itself.
                        return None
                    # "No Greenhouse at all" is checked literally rather than inferred
                    # from a slug match that failed. A page can name greenhouse.io in a
                    # snippet this parser cannot read, and calling that a departure from
                    # the ATS retires a row that is still live. Measured 2026-09-20: the
                    # careers roots of Riot, Airbnb, NVIDIA and Disney ALL come back with
                    # no "greenhouse.io" in the served HTML, Riot included, and Riot is a
                    # real Greenhouse board. So this test is only safe where something
                    # else already established the ATS, which `id_declared` now does.
                    if pst == 200 and "greenhouse.io" not in (phtml or "").lower():
                        # The careers page loads and contains no Greenhouse at all,
                        # so the company has left the ATS this row was scraped from.
                        # The row can never resolve and should stop recurring. This
                        # verdict is real (Unity's board retired 2026-07-27, four slugs
                        # all 404), but portals.yml has already been asked by the time
                        # it is reached, so it can no longer fire on a slug we guessed
                        # wrong. Name what was tried, because the verdict prunes rows.
                        return dict(ats="greenhouse", live=None, status=st, stale_ats=True,
                                    note="company no longer uses Greenhouse; inbox row is "
                                         f"stale (tried {boards}, portals.yml first)")
                    return dict(ats="greenhouse", live=None, status=st,
                                note=f"no valid board among {boards}; HTTP {st} may be a "
                                     f"bad guess, not a closure")
                if job_status.get(good) not in GONE:
                    # The board that exists is not the board that said the job was gone.
                    return dict(ats="greenhouse", live=None, status=job_status.get(good),
                                note=f"board {good} exists, but ITS answer for the job was "
                                     f"HTTP {job_status.get(good)}, which is not a closure; "
                                     f"the {st} came from a different candidate")
                if not id_declared and not board_owns_host(listing, u):
                    # A board by this name exists, but BOTH halves of the key were ours:
                    # the slug guessed off the hostname, the id read out of a path. A
                    # same-named board belonging to a different company makes the
                    # board-exists test worthless on its own, and that is not
                    # hypothetical. Measured 2026-09-20: www.disneycareers.com yields
                    # the candidate slug "disney", the Greenhouse board "disney" exists
                    # and answers 200, every Radancy id 404s inside it, and a LIVE
                    # Disney posting returning HTTP 200 was resolved CLOSED. It was
                    # deterministic rather than unlucky: it fired for every
                    # disneycareers URL, live or dead, because a Radancy id can never
                    # appear in Greenhouse's namespace.
                    return None
            # Say which evidence closed it. The guessed path reaches here having PROVED the
            # board exists; the direct-URL path never looks, because the slug came from the
            # URL, and it was still claiming "on a board that exists". Temporal's rows are
            # the case that showed it: their board answers 404 and the note asserted the
            # opposite. The verdict was right and the reason was invented.
            return dict(ats="greenhouse", live=False, status=st,
                        note=(f"job HTTP {st} on the board named in the URL = closed" if m
                              else f"job HTTP {st} on a board that exists = closed"))
        # No decline here, deliberately. The safety property is narrower than "an
        # uncorroborated guess must stay silent": it is that an uncorroborated guess must
        # never CLOSE a row. A transport failure or a 500 is not evidence that this host
        # is on some other ATS, and `live=None` makes no claim about the posting either
        # way, so reporting it costs nothing and keeps the branch visible to the routing
        # test. Every path that could reach `live=False` or `stale_ats` is guarded above.
        return dict(ats="greenhouse", live=None, status=st, note="not retrievable")
    return None


# A host-shaped segment sitting inside a path or a query: two or more dot-separated labels
# ending in something TLD-shaped, followed by a separator, which a redirect destination
# always has. Candidates only; maps_to_a_board() decides.
#
# THE SEPARATOR IS `/`, `?` OR `#`, not `/` alone. A destination
# with no path still has somewhere to put its requisition:
# `careers.acme.com?job=R185011` and `careers.acme.com#R185011` are both real addresses,
# and a tracker percent-encodes the `?` as readily as the slash. This is the same
# three-separator rule the OUTER host cut in wraps_another_url() already uses, applied one
# place and not the other, a shape this codebase has hit repeatedly.
EMBEDDED_HOST = re.compile(r"(?<![\w.-])((?:[\w-]+\.)+[a-z]{2,24})[/?#]", re.I)


def maps_to_a_board(host):
    """Would this resolver turn `host` into a board of its own, via portals.yml?

    The question the wrapper detector needs and cannot ask of a vendor list: careers
    .adobe.com is not an ATS hostname, and this file maps it to adobe/wd5 all the same.
    Asked of the same functions the resolver itself uses, so the two can never disagree
    about which hosts are mapped.
    """
    u = f"https://{host}/"
    return bool(portal_workday(u)) or bool(portal_boards(u))


def wraps_another_url(url):
    """Does this url carry a SECOND posting's address inside it?

    A posting url never legitimately contains another one, so a second scheme means a
    click tracker, a redirect or a login bounce carrying somebody else's posting. The
    encoded spelling counts, since that is how a query parameter usually holds one.

    AND THE SCHEME IS OFTEN DROPPED, which counting schemes cannot see.
    `https://tracker.example/r/foo.successfactors.com/job/x/123456` holds one
    scheme and is still a wrapper. Anchoring the adapters, done earlier, stops
    the embedded posting being RESOLVED, and does nothing about a branch that reads the
    OUTER url's status: the SuccessFactors branch closed on the tracker's own 404 through
    `not (st == 200 and body)`, and last_resort would do the same for any host. That is
    the general shape, so the fix belongs here rather than in either branch.

    Lives here rather than in inbox-liveness.py, which had the first copy: this module
    owns url handling, every caller of resolve() is exposed to the same problem, and two
    copies of a rule is the drift this file has spent a day removing.
    """
    s = str(url or "")
    if len(re.findall(r"https?://", s, re.I)) > 1:
        return True
    if re.search(r"https?(%3a|%3A)(%2f|%2F){2}", s):
        return True
    # EVERYTHING AFTER THE OUTER HOST is scanned, query and fragment included. Cutting the
    # query first was the obvious move and it is wrong: a query
    # parameter is the commonest place a tracker puts its destination, and
    # `https://tracker.example/c?url=jobs.ashbyhq.com/acme/<id>` then read as an ordinary
    # url, fell through the anchored adapters to last_resort() and was closed on the
    # tracker's own 404. Only the HOST has to come off, because the host is the one part
    # that is legitimately this row's own.
    #
    # Percent-decoded first, so an encoded separator counts: `...%2Facme%2F<id>` is the
    # same destination written differently, and a rule that reads only the literal spelling
    # is a rule a tracker defeats by accident.
    #
    # The host is cut at the first `/`, `?` or `#`, whichever comes first, and not at `/`
    # alone: `tracker.example?url=jobs.ashbyhq.com/acme/x` has its first slash INSIDE the
    # embedded address, so cutting there removes the very host being looked for. The scheme
    # is optional throughout, because this toolchain routes scheme-less urls on purpose and
    # an inbox row can be stored without one: cutting `^https?://[^/]*` in one step leaves
    # a bare `job-boards.greenhouse.io/cresta/jobs/4233080640` entirely intact, and it then
    # reads as a url wrapping ITSELF. That is the over-refusal direction, which loses rows
    # silently, and an existing routing case caught it within the minute.
    bare = re.sub(r"^https?://", "", urllib.parse.unquote(s), flags=re.I)
    cut = [i for i in (bare.find(c) for c in "/?#") if i >= 0]
    rest = bare[min(cut):] if cut else ""
    if ATS_IN_PATH.search(rest):
        return True
    # A vendor list cannot be the whole rule, because this resolver also maps COMPANY-HOSTED
    # front ends. careers.adobe.com and careers.blizzard.com are
    # the human faces of Workday tenants portals.yml records, and portal_workday() keys on
    # the PARSED host, so a wrapper carrying one of them matched nothing, fell through to
    # last_resort() and was closed on the tracker's own 404.
    #
    # So the second half asks the question by DATA rather than by another list: is any
    # host-shaped thing in here one this resolver would map to a board? That covers Adobe
    # and Blizzard today and every portals.yml entry added later, with nothing to keep in
    # step. A false positive needs a host-shaped segment that portals.yml also recognises,
    # and it costs an unknown rather than a wrong closure.
    return any(maps_to_a_board(h) for h in EMBEDDED_HOST.findall(rest))


def ashby_record_is(j, jid):
    """True when Ashby posting record `j` IS posting `jid`: its own `id`, or the last
    path segment of its own jobUrl/applyUrl. Never a substring of the whole record,
    since a description may link a sibling posting by its uuid."""
    jid = jid.lower()
    if str(j.get("id") or "").lower() == jid:
        return True
    for k in ("jobUrl", "applyUrl"):
        u = str(j.get(k) or "").lower().split("?")[0].rstrip("/")
        if u.endswith("/application"):
            u = u[: -len("/application")]
        if u and u.rsplit("/", 1)[-1] == jid:
            return True
    return False


def resolve(url):
    u = canonical_workday_url(url.strip())
    # A wrapper is refused outright, not unwrapped. Cutting the query is not enough
    # because the embedded url can sit in the PATH, and every adapter below searches for
    # a host and path shape wherever it appears. Which of the two postings the row is
    # about is not answerable here, so nothing is claimed.
    #
    # AND NOTHING IS CLOSED EITHER, which the first version of this got wrong. It handed
    # the wrapper to last_resort() on the reasoning that a
    # status probe of the outer url is safe because it "can only ever close it". That is
    # the whole bug stated as though it were the safeguard: last_resort closes on 404 and
    # 410, and a dead click-tracking or redirect endpoint answers exactly that while the
    # posting it points at is untouched. Tracking links rot on their own schedule, so the
    # outer status is evidence about the REDIRECT. It is the same provenance rule this
    # file already applies to an inferred Greenhouse slug and to an Eightfold domain
    # derived from a hostname: something that cannot identify the posting may report what
    # it finds, and may never report an absence.
    if wraps_another_url(u):
        return dict(ats="unsupported", live=None, url=u,
                    note="this url wraps another posting's url, so which posting the row "
                         "is about is not answerable here; the outer redirect's own "
                         "status is evidence about the redirect and not about either "
                         "posting, so liveness is unknown")
    # The OUTER url: query and fragment cut. Every adapter below matches a host and path
    # shape, and a posting url riding inside a redirect or tracking parameter belongs to
    # another row entirely, so searching the whole string lets an embedded Ashby or Lever
    # posting be resolved and ITS verdict returned for this one. Only the two branches
    # that genuinely read the query keep `u`: the Greenhouse gh_jid, and Eightfold's
    # `?domain=` tenant parameter. The selftest asserts that list has not grown.
    ou = u.split("?")[0].split("#")[0]
    # Positive rules first, every one of them, and the guess last. The order below is
    # load-bearing: each branch matches a shape its own ATS is the only issuer of.
    gh = greenhouse_claim(u, allow_inference=False)
    if gh:
        return gh

    # A company-hosted front end over a portals.yml Ashby board, carrying the posting uuid
    # in its path. The uuid is READ from the company's path, not declared by Ashby, so this
    # route may report the posting it finds and never an absence: a front end that minted
    # its own uuid would otherwise retire every live row on the board.
    org = portal_ashby(ou)
    # Matched against the PATH alone: the host is portal_ashby()'s question, already asked.
    am = re.search(r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?=/|$)",
                   urllib.parse.urlsplit(ou if "://" in ou else "https://" + ou).path)
    if org and am and not re.match(OUTER_HOST + r"jobs\.ashbyhq\.com/", ou):
        got = resolve(f"https://jobs.ashbyhq.com/{org}/{am.group(1)}")
        if got and got.get("live") is True:
            return dict(got, via=f"portals.yml Ashby board {org}")
        return dict(ats="ashby", live=None, org=org,
                    note=f"company front end over the Ashby board {org}; the id is read from "
                         f"the company's path, not declared by Ashby, so its absence from the "
                         f"board closes nothing; liveness is unknown")

    # An Ashby org slug may carry a DOT (kraken.com, magic.dev); `[\w-]+` routed none of
    # them, so every such posting fell through to an unread "unknown" (2026-10-27).
    # inbox-liveness.py already spelled it `[\w.-]+`.
    m = re.search(OUTER_HOST + r"jobs\.ashbyhq\.com/([\w.-]+)/([0-9a-f-]{16,})", ou)
    if m:
        org, jid = m.group(1), m.group(2)
        st, d = board_fetch(f"https://api.ashbyhq.com/posting-api/job-board/{org}?includeCompensation=true",
                            lambda body: jload(body, need=("jobs",)))
        if d is not None:
            if d is UNREADABLE:
                return unreadable("ashby", st, "the posting API response")
            postings = [j for j in d["jobs"] if isinstance(j, dict)] if isinstance(d["jobs"], list) else []
            for j in postings:
                # Match the posting's OWN id, never a substring of the whole record:
                # a body that links another posting carries that posting's uuid, and
                # the old `jid in json.dumps(j)` returned the first record mentioning
                # it (a posting resolved as the board's General Application).
                if ashby_record_is(j, jid):
                    txt = clean(j.get("descriptionHtml") or j.get("descriptionPlain") or "")
                    # Ashby's remote option often lives in secondaryLocations rather
                    # than the primary string: GC AI posts "San Mateo, California" with
                    # a secondary "Remote - United States". Returning only the primary
                    # made it read as Bay Area and auto-skip, discarding a role the candidate can
                    # actually take. Fold them in the way the Workday branch already does.
                    locs = [j.get("location", "")] + [
                        (sl or {}).get("location", "")
                        for sl in (j.get("secondaryLocations") or [])]
                    locs = [l for l in dict.fromkeys(locs) if l]
                    # includeCompensation=true was requested and never read; the band
                    # often lives only there. When it exists it is the authority; see
                    # prefer_structured().
                    jc = j.get("compensation") or {}
                    a_pay, a_summary = ashby_pay(jc)
                    has_band = isinstance(jc, dict) and (
                        any(isinstance(c, dict) and c.get("compensationType") == "Salary"
                            and (c.get("minValue") or c.get("maxValue"))
                            for c in jc.get("summaryComponents") or [])
                        or bool(_band_figures(jc.get("scrapeableCompensationSalarySummary")
                                              or jc.get("compensationTierSummary") or "")))
                    return dict(ats="ashby", live=True, title=j.get("title"),
                                location=" | ".join(locs),
                                pay=prefer_structured(pays(txt), a_pay, has_band),
                                comp_summary=a_summary, jd=txt,
                                org=org, remote_txt=bool(j.get("isRemote")),
                                posted=posted_iso(j.get("publishedAt")))
            # AN EMPTY BOARD CLOSES NOTHING. `{"jobs": []}`
            # parses, so `need=("jobs",)` is satisfied and the loop above simply finds
            # nothing, which read as "absent from board" and retired every row on that
            # board. CLAUDE.md records the bare `patronus` Ashby board as a decoy serving
            # an empty array while the real board is `patronusaiinc`.
            return board_absence("ashby", len(postings), status=st, org=org)
        # The posting API answered something other than 200, which says nothing about the
        # board: it is opt-in, and an org that never enabled it answers 404 for ever. Read
        # the pages the way a browser would before returning any verdict at all.
        pst, page = fetch(f"https://jobs.ashbyhq.com/{org}/{jid}")
        got = ashby_from_page(page, org, jid) if pst == 200 else None
        if got:
            got["status"] = st
            return got
        _, rows = board_fetch(f"https://jobs.ashbyhq.com/{org}",
                              lambda page: _ashby_embed.postings(page, org))
        rows = rows or []
        for r in rows:
            if str(r.get("id", "")).lower() == jid.lower():
                # On the board but not readable on its own page. Live, with the listing's
                # fields and no JD, and it SAYS there is no JD: a packet built from this
                # scores lane signals on nothing, and silence there reads as a bad fit
                # rather than as missing evidence.
                return dict(ats="ashby", live=True, title=r.get("title"), org=org,
                            location=r.get("location") or None, jd="",
                            pay=ashby_summary_pay(r.get("comp")), embedded=True, status=st,
                            comp_summary=r.get("comp") or None,
                            note="read from the embedded board; the listing carries no JD",
                            remote_txt=says_remote(r.get("workplace"), r.get("location")))
        # The board page parsed and this id is not on it: the same evidence as the API path
        # above. A page that yielded no posting is "not checked", not "nothing found".
        return board_absence("ashby", len(rows), status=st)

    m = re.search(OUTER_HOST + r"jobs\.lever\.co/([\w-]+)/([0-9a-f-]{16,})", ou)
    if m:
        st, body = fetch(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}")
        if st == 200 and body:
            d = jload(body, need=("text",))
            if d is UNREADABLE:
                return unreadable("lever", st, "the postings API response")
            txt = lever_body(d)
            # Lever keeps the remote option in categories.allLocations while
            # categories.location shows only ONE of them, and they disagree. Waabi's
            # "Simulation Assets & Content Systems" req reads "Toronto, ON" as its
            # primary and lists "Remote US & Canada" only in allLocations, so reading
            # the primary alone auto-skipped the best-fitting role of the whole sweep.
            # Third ATS today with this exact shape, after Ashby's secondaryLocations
            # and Workday's additionalLocations: assume every board has one.
            cats = d.get("categories") or {}
            locs = [cats.get("location", "")] + list(cats.get("allLocations") or [])
            locs = [l for l in dict.fromkeys(locs) if l]
            # The band often lives ONLY in the structured salaryRange, never in the body.
            # When it exists it is the authority; see prefer_structured().
            sr = d.get("salaryRange")
            sr_pay, sr_summary = lever_pay(sr)
            has_sr = isinstance(sr, dict) and any(sr.get(k) not in (None, "") for k in ("min", "max"))
            return dict(ats="lever", live=True, title=d.get("text"), org=m.group(1),
                        posted=posted_iso(d.get("createdAt")),
                        location=" | ".join(locs),
                        pay=prefer_structured(pays(txt), sr_pay, has_sr),
                        comp_summary=sr_summary, jd=txt,
                        workplace=d.get("workplaceType"),
                        remote_txt=says_remote(*locs, txt))
        return dict(ats="lever", live=unresolved(st), status=st,
                    note=gone_note(st))

    # Rippling. The posting page is a Next.js render of the same record the public
    # job-board API serves, so the API is read and the page never is. `uuid` is the
    # posting's own field and is checked against the url's, because finding a posting is
    # not finding THIS posting.
    m = RIPPLING_URL.search(ou)
    if m:
        slug, uuid = m.group(1), m.group(2).lower()
        st, body = fetch(f"{RIPPLING_API}/{slug}/jobs/{uuid}")
        if st == 200 and body:
            d = jload(body, need=("uuid", "name"))
            if d is UNREADABLE:
                return unreadable("rippling", st, "the job-board API response")
            if str(d.get("uuid")).lower() != uuid:
                return unreadable("rippling", st, "a record for a different posting uuid")
            return rippling_record(d, slug, status=st)
        return confirmed_absence("rippling", st, f"{RIPPLING_API}/{slug}/jobs",
                                 lambda j: str(j.get("uuid") or "").lower(), uuid, org=slug)

    # Oracle Recruiting Cloud (Fusion HCM Candidate Experience). The page is a client-side
    # app; the public recruitingCEJobRequisitionDetails resource serves the same record by
    # requisition id, no site number needed (reqs on this host otherwise arrive untitled).
    # An EMPTY result closes nothing: no board listing is read to confirm an absence, and a
    # requisition can drop out of the external feed for reasons other than closing.
    m = ORACLE_HCM_URL.search(ou)
    if m:
        host, rid = m.group(1).lower(), m.group(2)
        st, body = fetch(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                         f"?expand=all&onlyData=true&finder=ById;Id=%22{rid}%22")
        d = jload(body, need=("items",)) if st == 200 and body else UNREADABLE
        if d is UNREADABLE:
            return unreadable("oracle-hcm", st, "the requisition-details response")
        items = [i for i in d.get("items") or [] if isinstance(i, dict)]
        if not items:
            return dict(ats="oracle-hcm", live=None, status=st,
                        note="the external requisition feed returned nothing for this id; "
                             "that is not shown to be a closure, so liveness is unknown")
        if str(items[0].get("Id")) != rid:
            return unreadable("oracle-hcm", st, "a record for a different requisition id")
        return oracle_hcm_record(items[0], status=st)

    # Gem. REST for the posting (liveness, title, JD, offices), GraphQL for the band only;
    # see GEM_GQL. A GraphQL failure costs the band and the remote flags, never the verdict.
    m = GEM_URL.search(ou)
    if m:
        board, pid = m.group(1), m.group(2)
        st, body = fetch(f"{GEM_API}/{board}/job_posts/{pid}")
        if st == 200 and body:
            d = jload(body, need=("id", "title"))
            if d is UNREADABLE:
                return unreadable("gem", st, "the job-board API response")
            if str(d.get("id")) != pid:
                return unreadable("gem", st, "a record for a different posting id")
            gst, body2 = post(GEM_GQL, {"operationName": "ExternalJobPosting",
                                        "query": GEM_GQL_QUERY,
                                        "variables": {"boardId": board, "extId": pid}})
            g = (jload(body2, need=("data.oatsExternalJobPosting.extId",))
                 if gst == 200 and body2 else UNREADABLE)
            gp = None if g is UNREADABLE else g["data"]["oatsExternalJobPosting"]
            if gp is not None and gp.get("extId") != pid:
                gp = None
            return gem_record(d, board, gp, status=st)
        # base64 padding is not identity: the URL pattern admits no "=", so a listing id
        # written padded must still match it. Case is kept (Codex, 2026-10-29).
        return confirmed_absence("gem", st, f"{GEM_API}/{board}/job_posts/",
                                 lambda j: str(j.get("id") or "").rstrip("="), pid.rstrip("="),
                                 org=board)

    # The locale used to be a LENGTH test, `(?:[\w-]{2,5}/)?`, and CLAUDE.md already
    # records why that is wrong in the other direction: Autodesk's Workday site is
    # literally `Ext`, so a length bound cannot tell a locale from a site. This is the same
    # bug read the other way. On a URL that carries a locale and NO site,
    # `.../nvidia.wd5.myworkdayjobs.com/en/job/US-CA-Remote/X_JR2620896`, the engine
    # backtracks the optional group away and reads the locale itself as the site, then
    # fabricates `/wday/cxs/nvidia/en/job/...`, an endpoint that has never existed. Its
    # 404 then CLOSED the row. inbox-liveness.py refuses exactly this URL by shape and
    # hands it here as unsettled, so the guard upstream was being undone downstream.
    m = WD_POSTING_URL.match(u.split("?")[0])
    if m and WD_LOCALE_ONLY.match(m.group(3)):
        return dict(ats="workday", live=None, org=m.group(1),
                    note=f"this url carries a locale ({m.group(3)}) where the Workday "
                         f"SITE belongs, so there is no board to ask; building a CXS "
                         f"path from it addresses an endpoint that does not exist and "
                         f"its 404 would be about the fabricated path, not the posting")
    if m:
        tenant, wd, site, path = m.groups()
        base = cxs_base(tenant, wd, site)
        st, body = fetch(f"{base}/{path}")
        if st == 200 and body:
            return cxs_record(st, body, "the CXS detail response")
        if st == 403:
            # Stale slug, not a closure. Ask the tenant for the current path.
            ep, searched = workday_reslug(tenant, wd, site, path)
            if ep:
                # The search FOUND the current path, so whatever its detail read says is
                # the answer; a failed read falling through to "absent = closed" below
                # used to retire a req the search had just located.
                return workday_detail(base, ep, "the re-slugged CXS detail response",
                                      reslugged=True)
            # Search saw nothing carrying this req id, which for Workday means the
            # posting is no longer in the active index. That verdict rests entirely on
            # the search having RUN: if CXS refused it, timed out or returned something
            # unparseable, nothing was read and the same empty hand would retire a live
            # req. Same rule as the Ashby board fallback above and as inbox-liveness:
            # an absent id is evidence only when the board was read cleanly.
            if searched:
                return dict(ats="workday", live=False, status=403,
                            note="slug stale and req absent from tenant search = closed")
            if not workday_req(path.split("?")[0]):
                return dict(ats="workday", live=None, status=403,
                            note="slug stale and no requisition id could be read from the "
                                 "path, so there was nothing to search for; liveness "
                                 "unknown, not closed")
            return dict(ats="workday", live=None, status=403,
                        note="slug stale and the tenant search was unreadable, so nothing "
                             "was checked; liveness unknown, not closed")
        return dict(ats="workday", live=unresolved(st), status=st,
                    note=gone_note(st))

    # Eightfold. Netflix was the first tenant seen and was written in hostname and all;
    # `/careers/job/<digits>` is Eightfold's shape everywhere, and jobs.nvidia.com serves
    # the identical apply API (verified 2026-09-20: /api/apply/v2/jobs/824350365339
    # ?domain=nvidia.com answers 200). Until this generalised, an NVIDIA Eightfold URL
    # fell past every adapter to the Greenhouse guess and came back "company no longer
    # uses Greenhouse", about NVIDIA.
    #
    # The tenant `domain` parameter is NOT derivable from the hostname, and assuming it
    # were would rebuild the exact defect this file spent the day paying off. Netflix is
    # its own counterexample: host explore.jobs.netflix.NET, domain netflix.COM. Further
    # out, mercadolibre.eightfold.ai publishes domain mercadolibre.com and
    # anywhere.eightfold.ai publishes volkscience.com, which no hostname arithmetic
    # reaches. So provenance decides authority here exactly as it does for a Greenhouse
    # job id: a domain the link itself declares, or one this file records against a host
    # somebody verified, may close a row; one derived from the hostname may report a
    # posting it finds and may report not knowing, and may never report a closure,
    # because a 404 from the wrong tenant and a 404 from a retired posting are one 404.
    m = re.search(r"^https?://([^/]+)/careers/job/(\d+)", ou)
    if m:
        ehost, ejid = m.group(1).lower(), m.group(2)
        dm = re.search(r"[?&]domain=([\w.-]+)", u)
        domain = dm.group(1) if dm else EIGHTFOLD_DOMAINS.get(ehost)
        declared = domain is not None
        if not domain:
            labels = ehost.split(".")
            domain = f"{labels[-2]}.com" if len(labels) > 1 else ""
        ats = "netflix" if "netflix" in ehost else "eightfold"
        st, body = fetch(f"https://{ehost}/api/apply/v2/jobs/{ejid}?domain={domain}")
        if st == 200 and body:
            # The posting record is NESTED here and may sit under `job`, under `data` or
            # at the top level, so the declaration names the nested field in each of the
            # three places it can appear. {"job": {}} used to satisfy a bare `job` check
            # and then yield live=True with a null title, which is the unread-as-verdict
            # failure one level down; the dotted paths are what _present() walks.
            d = jload(body, need=(("job.name", "data.name", "name"),))
            if d is UNREADABLE:
                return unreadable(ats, st, "the apply API response")
            j = d.get("job") or d.get("data") or d
            # Belt and braces: `need` proves SOME spelling carried a name, and this
            # proves the one the `or` chain picked is the same object.
            if not isinstance(j, dict) or j.get("name") is None:
                return unreadable(ats, st,
                                  "the posting record inside the apply API response")
            txt = clean(j.get("job_description", ""))
            return dict(ats=ats, live=True, title=j.get("name"), jd=txt,
                        org=(domain or ehost).split(".")[0],
                        location=" | ".join(j.get("locations") or [j.get("location", "")]),
                        pay=pays(txt), remote_txt=says_remote(txt))
        if declared:
            return dict(ats=ats, live=unresolved(st), status=st, note=gone_note(st))
        return dict(ats=ats, live=None, status=st,
                    note=f"tenant domain {domain!r} was derived from the hostname rather "
                         f"than declared, so HTTP {st} cannot tell a retired posting from "
                         f"the wrong tenant; liveness unknown")

    sr = smartrecruiters_ref(ou)
    if sr:
        company, ids = sr
        st, body = 0, ""
        for rid in ids:
            st, body = fetch(
                f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{rid}")
            if st == 200 and body:
                break
        if st == 200 and body:
            d = jload(body, need=("name",))
            if d is UNREADABLE:
                return unreadable("smartrecruiters", st, "the postings API response")
            loc = d.get("location") or {}
            parts = [loc.get("city"), loc.get("region"), loc.get("country")]
            txt = clean(json.dumps(d.get("jobAd", {})))
            return dict(ats="smartrecruiters", live=True, title=d.get("name"),
                        posted=posted_iso(d.get("releasedDate")),
                        org=company, company=stated_employer(d, "company", "name"),
                        location=", ".join([p for p in parts if p]), jd=txt, pay=pays(txt),
                        remote_txt=bool(loc.get("remote")) or
                                   says_remote(txt))
        return dict(ats="smartrecruiters", live=unresolved(st), status=st,
                    note=gone_note(st))


    m = re.search(OUTER_HOST + r"jobs\.apple\.com/[\w-]+/details/([\w-]+)", ou)
    if m:
        st, body = fetch(u)
        d = apple_jobs_data(body) if st == 200 and body else None
        if d:
            locs = [", ".join([x for x in (l.get("city"), l.get("stateProvince"),
                                           l.get("countryName") or l.get("country")) if x])
                    for l in (d.get("locations") or [])]
            locs = [l for l in locs if l]
            txt = clean(" ".join(str(d.get(k) or "") for k in (
                "jobSummary", "description", "minimumQualifications",
                "preferredQualifications", "postingFooters")))
            # homeOffice False plus a named campus is Apple's onsite shape. The band
            # spans two levels when lowJobTitle and highJobTitle differ, which changes
            # what the posted range means, so surface both.
            lvl = [d.get("lowJobTitle"), d.get("highJobTitle")]
            lvl = " to ".join([x for x in dict.fromkeys([l for l in lvl if l])])
            return dict(ats="apple", live=True, title=d.get("postingTitle"), org="apple",
                        location=" | ".join(locs) or None, jd=txt, pay=pays(txt),
                        req_id=d.get("jobNumber") or d.get("reqId"), level=lvl or None,
                        remote_txt=bool(d.get("homeOffice")) or
                                   says_remote(txt))
        # 410 joins 404 here for the same reason it does everywhere else: Apple's detail
        # page answering either is Apple saying the posting is not there, and the branch
        # below would otherwise report a stated removal as "re-check the parser".
        if st in GONE:
            return dict(ats="apple", live=False, status=st,
                        note=f"detail page gone (HTTP {st}) = closed")
        rs = apple_route_status(body) if st == 200 else None
        if rs in GONE:
            return dict(ats="apple", live=False, status=st,
                        note=f"detail page's own router reports jobDetails {rs} = closed")
        return dict(ats="apple", live=None, status=st,
                    note="page fetched but no jobsData block; Apple may have changed the "
                         "embed, re-check the parser before trusting a verdict")

    if re.search(OUTER_HOST + r"amazon\.jobs/", ou, re.I):
        # amazon.jobs answers scripted requests with 406 and an anti-bot HTML page on
        # every variant tried: the .json endpoint, the slugged .json, with and without
        # an Accept header. There is no verdict to be had over plain HTTP, and guessing
        # one would be worse than admitting it.
        return dict(ats="amazon", live=None,
                    note="amazon.jobs blocks scripted access (406). Resolve with Playwright.")

    # SuccessFactors career sites. Lionsgate is the one that surfaced, but the same
    # markup backs many employers, so match the platform rather than the tenant.
    sf_named = re.search(r"successfactors", ou, re.I)
    if sf_named or re.search(r"/job/[^/]+/\d{6,}/?$", ou, re.I):
        st, body = fetch(u)
        if st == 200 and body and re.search(r"successfactors", body, re.I):
            title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', body)
            txt = clean(body)
            loc = re.search(r"Location:\s*([A-Za-z][^#|]{3,60}?)\s*(?:#|Date|Req|$)", txt)
            return dict(ats="successfactors", live=True,
                        title=html.unescape(title.group(1)).strip() if title else None,
                        location=loc.group(1).strip() if loc else None,
                        jd=txt, pay=pays(txt),
                        remote_txt=says_remote(txt))
        # Decline ONLY when a page was actually read and DISPROVED the platform. The shape
        # `/job/<slug>/<digits>` is a common layout rather than a SuccessFactors signature:
        # it also matches builtin.com, whose row was answered "not retrievable" by an
        # adapter for an ATS it has never used, while its own page carried a schema.org
        # JobPosting stating the req expired in June. Claiming a URL you cannot read is
        # worse than declining it, because everything downstream is denied its turn.
        #
        # Narrow on purpose. Lionsgate IS SuccessFactors and its URL never says so, so a
        # decline on every unconfirmed shape would throw away a working adapter: a 404 or
        # 410 there is real evidence about the posting whatever the platform, and a
        # transport failure has disproved nothing at all.
        if sf_named or not (st == 200 and body):
            return dict(ats="successfactors", live=unresolved(st), status=st,
                        note=gone_note(st))

    # Workable. The account-scoped v1 API is public and authoritative; state
    # "published" is the liveness signal and "remote" is a real boolean rather than a
    # word to be grepped out of a location string.
    m = re.search(OUTER_HOST + r"apply\.workable\.com/([\w-]+)/j/([A-Za-z0-9]+)", ou)
    if m:
        acct, code = m.group(1), m.group(2)
        st, body = fetch(f"https://apply.workable.com/api/v1/accounts/{acct}/jobs/{code}")
        if st == 200 and body:
            # `state` is the liveness signal, so an absent one compared unequal to
            # "published" and closed the posting. The other direction of the same bug:
            # Lever and Greenhouse above returned live=True for the identical `{}`.
            d = jload(body, need=("title", "state"))
            if d is UNREADABLE:
                return unreadable("workable", st, "the account API response")
            locs = []
            for L in (d.get("locations") or [d.get("location") or {}]):
                part = ", ".join([x for x in (L.get("city"), L.get("region"),
                                              L.get("country")) if x])
                if part:
                    locs.append(part)
            if d.get("remote") and not any("remote" in l.lower() for l in locs):
                # Keep the flag visible in the string too, so downstream location
                # rules that only read text still see it.
                locs.append("Remote")
            txt = clean(d.get("description", "") or "")
            return dict(ats="workable", live=(d.get("state") == "published"),
                        title=d.get("title"), org=acct,
                        location=" | ".join(dict.fromkeys(locs)) or None,
                        jd=txt, pay=pays(txt), remote_txt=bool(d.get("remote")),
                        status=st)
        return dict(ats="workable", live=unresolved(st), status=st,
                    note=gone_note(st))


    # Breezy. The company board is public at /json; individual posting URLs 302, so match
    # the position by the id that prefixes the URL slug.
    m = re.search(OUTER_HOST + r"([\w-]+)\.breezy\.hr/p/([0-9a-f]+)", ou)
    if m:
        org, pid = m.group(1), m.group(2)
        st, board = board_fetch(f"https://{org}.breezy.hr/json", lambda body: jload(body, want=list))
        if board is not None:
            if board is UNREADABLE:
                return unreadable("breezy", st, "the board JSON")
            # Only posting RECORDS count toward the read: a list of scalars parsed and
            # still held no posting, so board_absence() below keeps it from closing.
            postings = [j for j in board if isinstance(j, dict)]
            for j in postings:
                if str(j.get("id", "")).lower() != pid.lower():
                    continue
                places = j.get("locations") or [j.get("location") or {}]
                name = lambda v: v.get("name") if isinstance(v, dict) else v
                locs = []
                for L in places:
                    s = ", ".join(x for x in (name(L.get(k)) for k in ("city", "state", "country")) if x)
                    if L.get("is_remote"):
                        s = (s + " | Remote").strip(" |")
                    if s:
                        locs.append(s)
                sal = j.get("salary") or {}
                paytxt = " ".join(str(sal.get(k, "")) for k in ("min", "max", "currency"))
                jd = clean(j.get("description", "") or "")
                return dict(ats="breezy", live=True, title=j.get("name"), org=org,
                            location=" | ".join(dict.fromkeys(locs)) or None,
                            jd=jd, pay=pays(paytxt) or pays(jd),
                            remote_txt=any(L.get("is_remote") for L in places))
            return board_absence("breezy", len(postings), status=st)
        return dict(ats="breezy", live=None, status=st, note="board not retrievable")

    # GitHub's own careers site (Avature-backed), not Greenhouse. Paged JSON API.
    m = re.search(OUTER_HOST + r"github\.careers/careers-home/jobs/(\d+)", ou)
    if m:
        want = m.group(1)
        # An absence closes a row only when the walk READ THE WHOLE BOARD: it ended on its
        # own, and read as many postings as the board's first page said it holds. It
        # used to answer "may be closed" even after reading 73 of 73, so two closed
        # GitHub reqs on 2026-10-09 had to be settled by hand. `totalCount` is latched
        # from page one only (CrowdStrike's later pages report 0), and a board serving
        # FEWER than its own count is a response disagreeing with itself, not a closure.
        total, seen = None, 0
        for page in range(1, 8):
            st, env = board_fetch(f"https://www.github.careers/api/jobs?page={page}&limit=100",
                                  lambda body: jload(body, need=("jobs",)))
            if env is None:
                break
            if env is UNREADABLE:
                return unreadable("github", st, f"page {page} of the jobs API")
            if page == 1 and isinstance(env.get("totalCount"), int):
                total = env["totalCount"]
            rows = env.get("jobs", []) or []
            seen += len(rows)
            for r in rows:
                d = r.get("data") or {}
                if str(d.get("req_id") or d.get("slug")) != want:
                    continue
                locs = [x for x in (d.get("location_name"), d.get("full_location")) if x]
                txt = clean(d.get("description", "") or "")
                return dict(ats="github", live=True, title=d.get("title"), org="github",
                            location=" | ".join(dict.fromkeys(locs)) or None,
                            jd=txt, pay=pays(txt),
                            remote_txt=says_remote(*locs, str(d.get("location_type") or "")))
            if not rows or (total is not None and seen >= total):
                break
        # `total` is latched on page one and `seen` only grows, so the read is whole exactly
        # when the walk stopped because it had read everything the board said it holds.
        return board_absence("github", seen, total=total, need_total=True, status=st)

    # Atlassian. Its posting pages are company-hosted, so no ATS host ever appears in a URL
    # and both reqs found on 2026-10-08 came back untitled. The whole board is one public
    # JSON array at /endpoint/careers/listings (349 postings that day), each record carrying
    # the id from the page URL, the title, EVERY location ("Remote - Remote" beside the
    # offices, which is where Atlassian's remote eligibility lives) and the description. The
    # pay zones are not in the JSON, only on the server-rendered page, so that is read too,
    # for the band alone; a page that fails costs the band and nothing else.
    m = re.search(OUTER_HOST + r"atlassian\.com/company/careers/details/(\d+)", ou)
    if m:
        jid = m.group(1)
        st, board = board_fetch("https://www.atlassian.com/endpoint/careers/listings",
                                lambda body: jload(body, want=list))
        if board is None:
            return dict(ats="atlassian", live=None, status=st, note="board not retrievable")
        if board is UNREADABLE:
            return unreadable("atlassian", st, "the listings JSON")
        # Only posting RECORDS count toward the read, as for Breezy.
        postings = [j for j in board if isinstance(j, dict) and j.get("id") is not None]
        for j in postings:
            if str(j.get("id")) != jid:
                continue
            # "Remote - Remote" is not a US entry: it sits on 96 postings outside the
            # Americas. The iCIMS portal each record names IS its region (careers-apac is
            # India and Australia, globalcareers is the UK and Europe), so a bare remote
            # entry is renamed for the region the gate can read, and only the Americas
            # portal keeps it bare.
            portal = ((j.get("portalJobPost") or {}).get("portalUrl") or "").lower()
            region = ("APAC" if "-apac-" in portal else
                      "EMEA" if re.search(r"//(?:globalcareers|globalmobility)", portal) else None)
            locs = [re.sub(r"\s+", " ", L).strip() for L in (j.get("locations") or [])
                    if isinstance(L, str) and L.strip()]
            if region:
                locs = [f"Remote - {region}" if L == "Remote - Remote" else L for L in locs]
            jd = clean(" ".join(str(j.get(k) or "")
                                for k in ("overview", "responsibilities", "qualifications")))
            pst, page = fetch(f"https://www.atlassian.com/company/careers/details/{jid}",
                              accept=HTML_ACCEPT)
            return dict(ats="atlassian", live=True, title=j.get("title"), org="atlassian",
                        location=" | ".join(dict.fromkeys(locs)) or None, jd=jd,
                        pay=(pays(clean(page)) if pst == 200 and page else []) or pays(jd),
                        remote_txt=says_remote(*locs))
        # The closure needs a board that plausibly IS the whole board. It carried 351
        # postings on 2026-10-08 in one unpaged array; a stub or a truncated answer that
        # still parses would otherwise close every row it happens to omit.
        return board_absence("atlassian", len(postings), min_board=ATLASSIAN_MIN_BOARD,
                             status=st)

    # Google careers. The page is client-rendered, but it embeds the posting as a JSON array
    # in its `ds:0` data block: id, title, responsibilities, qualifications, every location
    # and the description, so no browser is needed. Both DREAM-tier Google finds on
    # 2026-10-13 came back untitled before this. Google answers HTTP 200 even for an id that
    # does not exist; the block then carries gRPC status 5, NOT_FOUND, which is the API's
    # own statement about the requested id and the only error code treated as a closure.
    m = re.search(OUTER_HOST + r"(?:google\.com/about/careers/applications|careers\.google\.com)"
                  r"/jobs/results/(\d{6,})", ou)
    if m:
        jid = m.group(1)
        st, page = fetch(f"https://www.google.com/about/careers/applications/jobs/results/{jid}",
                         accept=HTML_ACCEPT)
        if st in GONE:
            return dict(ats="google", live=False, status=st, note=gone_note(st))
        if st != 200 or not page:
            return dict(ats="google", live=None, status=st, note="page not retrievable")
        return google_record(page, jid, st)

    # iCIMS. The human page is a single-page app whose job content lives in an IFRAME, so a
    # plain fetch of it returns 471KB of bundle and no title, and the resolver gave up. The
    # iframe view is server-rendered: `?in_iframe=1` returns the posting with its title in
    # `<title>`, and a requisition that does not exist answers **HTTP 410**, which is the
    # strongest closure signal there is. Both measured 2026-09-21 against GitHub's tenant.
    m = re.search(OUTER_HOST + r"([\w-]+)\.icims\.com/jobs/(\d+)", ou, re.I)
    if m:
        tenant, jid = m.group(1), m.group(2)
        st, body = fetch(f"https://{tenant}.icims.com/jobs/{jid}/job?in_iframe=1",
                         accept=HTML_ACCEPT)
        # 404 and 410 close through the unresolved(st) tail below.
        if st == 200 and body:
            t = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
            title = clean(t.group(1)) if t else ""
            # iCIMS serves its own not-found page with a 200 in some tenants, so the title
            # has to be read rather than the status trusted on its own.
            if title and not re.search(r"no longer available|does not exist", title, re.I):
                txt = clean(body)
                # clean() leaves the line breaks as a literal backslash-n, so the location
                # phrase has to be cut at one or it swallows the next heading: the first
                # version returned "Remote, United States\n Overview \n GitHub is se".
                loc = re.search(r"you can work from ([^.<]{3,60})", txt)
                return dict(ats="icims", live=True, org=tenant,
                            title=title.split(" in ")[0].split(" | ")[0].strip(),
                            jd=txt, pay=pays(txt),
                            location=(loc.group(1).split("\\n")[0].strip() if loc else None),
                            remote_txt=says_remote(txt))
            return unreadable("icims", st, "the iframe view (it loaded and named no job)")
        return dict(ats="icims", live=unresolved(st), status=st, note=gone_note(st))

    # No adapter matched. Three last resorts, best first: an authoritative lookup, then
    # an inference, then a bare status code.
    #
    # Several of these hosts are not really adapterless: they are human front ends for a
    # Workday tenant portals.yml already records, and the requisition id is sitting in
    # the URL path. careers.blizzard.com is xboxgaming/Blizzard_External_Careers and
    # careers.adobe.com is adobe/external_experienced, so those reqs get a real Workday
    # verdict with a location, a band and a JD, not a bare status code. Ask the file
    # before probing, the same ordering rule that stopped four live SentinelOne rows
    # being closed on a hostname guess.
    wd = portal_workday(u)
    # Query and fragment stripped BEFORE the id is read. A tracking parameter carrying a
    # req-shaped token is not this posting's requisition, which is the rule req_key() in
    # eval-blockers.py already states in as many words. Without it `?utm_campaign=JR48085`
    # is taken as the req, workday_by_req() then reports a clean miss as live=False, and
    # inbox-liveness --mark retires a row on the strength of a marketing tag.
    rid = WD_REQ_ID.search(ou)
    if wd and rid:
        got = workday_by_req(wd, rid.group(0))
        if got is not None:
            return got
    # Only now, with every positive rule declined and the file out of answers, is the
    # resolver allowed to guess that a long number in the path is a Greenhouse job id.
    # It declines rather than answering whenever nothing corroborates the guess, so the
    # worst it can do from here is stay silent.
    gh = greenhouse_claim(u, allow_inference=True)
    if gh:
        return gh
    # The tenant said nothing, there was no tenant, and the guess declined. Fall back to
    # the status code of the posting URL itself, which can only ever close a row, never
    # open one.
    return last_resort(u)


# URL shape -> expected ATS. Adding a generic numeric-id fallback for
# company-hosted Greenhouse boards silently hijacked Netflix and SmartRecruiters
# URLs, which also carry long numeric ids, and turned live postings into
# "closed". Routing is asserted now instead of assumed.
ROUTE_CASES = [
    ("https://explore.jobs.netflix.net/careers/job/712200781859-sr-ta?domain=netflix.com", "netflix"),
    # The same Eightfold shape under another tenant. Before this generalised, it fell
    # past every adapter to the Greenhouse guess, which answered "company no longer uses
    # Greenhouse" about NVIDIA.
    ("https://jobs.nvidia.com/careers/job/824350365339-senior-swe", "eightfold"),
    ("https://jobs.smartrecruiters.com/NBCUniversal3/794330812622252", "smartrecruiters"),
    ("https://www.riotgames.com/en/work-with-us/job/8372403/principal-swe", "greenhouse"),
    ("https://careers.airbnb.com/positions/6631030/", "greenhouse"),
    ("https://job-boards.greenhouse.io/cresta/jobs/5055750430", "greenhouse"),
    ("https://jobs.ashbyhq.com/deepgram/0f1db59b-b272-644c-af35-f84c91963e3b", "ashby"),
    ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-CA-Remote/X_JR2391853", "workday"),
    ("https://jobs.lever.co/magnopus/3f63e800-a195-3071-ffbc-5586041c6472", "lever"),
    # The three hosts that fell through to UNSUPPORTED on the 2026-08-24 sweep and
    # forced three packets to be hand-built. amazon.jobs and SuccessFactors also have
    # to beat the generic Greenhouse fallback, which claimed both on the long numeric
    # id in their paths, so these cases guard the routing order as much as the branch.
    ("https://jobs.apple.com/en-us/details/275158197-0670/lead-developer-ai-workflows", "apple"),
    ("https://www.amazon.jobs/en/jobs/11661130/ai-vfx-r-d-lead-ai-studios", "amazon"),
    ("https://jobs.lionsgate.com/Lionsgate/job/Santa-Monica-Director-CA-90404/1104510032/",
     "successfactors"),
    ("https://apply.workable.com/panorama-education/j/9200125A8B/", "workable"),
    ("https://rootstock-software.breezy.hr/p/fe71c039c890-agent-applied-ai-engineer", "breezy"),
    ("https://www.github.careers/careers-home/jobs/5537?lang=en-us", "github"),
    # Company-hosted, so no ATS hostname in the URL; the board is a public JSON array.
    ("https://www.atlassian.com/company/careers/details/26789", "atlassian"),
    # Google's careers page is client-rendered; the posting is a JSON block inside it.
    ("https://www.google.com/about/careers/applications/jobs/results/121322999171652885-x", "google"),
    ("https://careers.google.com/jobs/results/88114351423244330-research-engineer/", "google"),
    # iCIMS, the last host in a 1264-row inbox that nothing could read. Its human
    # page is a single-page app; the `?in_iframe=1` view is server-rendered.
    ("https://careers-githubinc.icims.com/jobs/5640/login", "icims"),
    # providers/smartrecruiters.mjs rewrites the API ref into THIS shape, and the old
    # ([\w-]+)/(\d+) pattern could not cross the slash before `postings`, so the pipeline's
    # own URLs answered "no API for this host" while the API answered 200 for them.
    ("https://jobs.smartrecruiters.com/Experian/postings/757675447924470", "smartrecruiters"),
    # The other public shape, {id}-{title-slug}, which the same widening has to keep.
    ("https://jobs.smartrecruiters.com/NBCUniversal3/794330812622252-senior-engineer",
     "smartrecruiters"),
    # Company-hosted Greenhouse whose board slug is nothing like its domain. Routing is
    # only half the story here; portal_boards() below is the half that was broken.
    ("https://www.sentinelone.com/jobs/?gh_jid=7260141299", "greenhouse"),
    # An Ashby org whose posting API is switched off. It must still route to ashby, since
    # the fallback that reads the board page lives inside that branch.
    ("https://jobs.ashbyhq.com/whatnot/e8760e88-1ecc-0bb9-564e-a726f5e7f568", "ashby"),
    # An org slug with a dot. `[\w-]+` could not route it (2026-10-27, from LinkedIn).
    ("https://jobs.ashbyhq.com/kraken.com/244da78f-b1fa-a1d2-6ece-a94612923f86", "ashby"),
    # Rippling and Gem answered "no API for this host" until 2026-10-29. Both have public
    # job-board APIs; Gem's ids are base64url on newer boards and uuids on older ones.
    ("https://ats.rippling.com/cerby/jobs/a2acbe6f-e43e-c9c2-1aef-4c03864e893f", "rippling"),
    ("https://ats.rippling.com/en-US/cerby/jobs/a2acbe6f-e43e-c9c2-1aef-4c03864e893f", "rippling"),
    ("https://jobs.gem.com/nominal/am9icG9zdDp7LtWwyt-ZLX3N-M7SHGRV", "gem"),
    ("https://jobs.gem.com/nominal/37c9854b-f1ea-4da6-a3f5-51e64923ae08", "gem"),
    ("https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/900001/", "oracle-hcm"),
    ("https://acme.fa.em3.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/2045", "oracle-hcm"),
]

# A miniature Ashby detail page. The real one is 52KB; what matters is the shape:
# window.__appData carrying a `posting` object whose reachable location is in
# secondaryLocationNames, plus a brace inside a JSON string to keep the matcher honest.
_ASHBY_PAGE = """
<html><body><script>
  window.__appData = {"organization":{"name":"Whatnot {HQ}"},"posting":{
    "id":"e8760e88-1ecc-0bb9-564e-a726f5e7f568","title":"AI Tooling Engineer",
    "locationName":"San Francisco, CA","workplaceType":null,"isListed":true,
    "secondaryLocationNames":["New York, NY","Los Angeles, CA"],
    "descriptionHtml":"&lt;p&gt;Build agent &amp;amp; eval tooling.&lt;/p&gt;",
    "scrapeableCompensationSalarySummary":"$200K - $260K"}};
</script></body></html>
"""
# The same page after the posting closed. Ashby answers 200 and still ships __appData;
# the `posting` key is simply gone. Reading "200 plus appData" as live would report every
# dead link as a live req.
_ASHBY_GONE = """
<html><body><script>
  window.__appData = {"organization":{"name":"Whatnot"},"jobBoard":{"jobPostings":[]}};
</script></body></html>
"""


# A Greenhouse record whose reachable location is NOT in location.name. This is the
# Crexi shape: a real but commute-blind country string, the actual site in offices[],
# and remote eligibility in metadata. Reading location.name alone turns it into "United
# States", which eval-prep fails as outside the commute ceiling, discarding a role the candidate
# could take with no error and no row.
_GH_HIDDEN_LOC = json.dumps({
    "title": "Staff AI Engineer",
    "location": {"name": "United States"},
    "offices": [{"name": "Los Angeles, CA"}],
    "metadata": [{"name": "Careers page remote eligible", "value": "Yes"}],
    "content": "&lt;p&gt;Build agent tooling. $210,000 - $260,000&lt;/p&gt;"})


def _fake_gh(only_slug=None, page="<html>a careers page naming no ATS at all</html>",
             body=None):
    """A stand-in fetch(): one Greenhouse board exists, everything else 404s.

    The verdict bugs all live at a CALL SITE rather than in a parser, so testing the
    parsers alone is not enough: deleting the portals lookup from resolve() leaves every
    parser test green while the resolver goes back to closing live rows.
    """
    body = body or json.dumps({"title": "Senior AI Platform Engineer",
                               "location": {"name": "United States - Remote"},
                               "content": "&lt;p&gt;Remote, United States. "
                                          "$184,000 - $253,000&lt;/p&gt;"})

    def _f(url, *a, **k):
        if "boards-api.greenhouse.io" in url:
            if only_slug and f"/boards/{only_slug}/" in url:
                return 200, body
            return 404, ""
        return 200, page
    return _f


def _fake_gh_named(slug, backlink_host=None, njobs=3):
    """A board that EXISTS under the guessed slug. `backlink_host` decides whose it is.

    The shape behind the 2026-09-20 false closure. `_fake_gh` cannot express it: there,
    a board either serves the req or does not exist, so "the board exists but belongs to
    somebody else" had no fixture and the bug had nowhere to be caught. Here the board
    answers 200 for its listing and 404 for the id, which is what a Greenhouse board does
    for every id issued by a different ATS, and the listing is the only thing that says
    which company it is.
    """
    listing = json.dumps({"jobs": [
        {"absolute_url": (f"https://{backlink_host}/en/job/{i}" if backlink_host
                          else f"https://job-boards.greenhouse.io/{slug}/jobs/{i}")}
        for i in range(njobs)]})

    def _f(url, *a, **k):
        if "boards-api.greenhouse.io" in url:
            # Order matters: the job URL contains the listing URL as a prefix.
            if re.search(rf"/boards/{slug}/jobs/\d", url):
                return 404, ""
            if f"/boards/{slug}/jobs" in url:
                return 200, listing
            return 404, ""
        return 200, "<html>a client-rendered careers shell naming no ATS</html>"
    return _f


def _fake_gh_split(statuses, listing_ok=(), backlink_host=None):
    """Per-board control over the JOB answer and the LISTING answer, separately.

    `_fake_gh` answers for a whole board at once, so it cannot express the two shapes
    that produced false closures: a board that exists while the job is absent, and one
    candidate board answering the job while a different candidate answers the listing.
    """
    def _f(url, *a, **k):
        mb = re.search(r"/boards/([\w.-]+)/jobs(?:/(\d+))?", url)
        if mb:
            b = mb.group(1)
            if mb.group(2):
                return statuses.get(b, 404), ""
            if b in listing_ok:
                jobs = [{"absolute_url": (f"https://{backlink_host}/job/{i}" if backlink_host
                                          else f"https://job-boards.greenhouse.io/{b}/jobs/{i}")}
                        for i in range(3)]
                return 200, json.dumps({"jobs": jobs})
            return 404, ""
        return 200, "<html>a client-rendered careers shell naming no ATS</html>"
    return _f


def behaviour_cases():
    """The four verdict bugs, pinned offline. Returns (failures, total)."""
    import unittest.mock as mock
    bad, total = 0, 0

    def check(ok, msg):
        nonlocal bad, total
        total += 1
        if not ok:
            bad += 1
            print(f"FAIL  {msg}")

    def with_fetch(fake, url):
        with mock.patch.object(sys.modules[__name__], "fetch", fake):
            return resolve(url)


    # ── BUG 1: portals.yml is the arbiter, not the hostname ──────────────
    # sentinelone.com serves its board under the slug `sentinellabs`. Every hostname
    # guess 404s, and the 404 path then answered "company no longer uses Greenhouse;
    # inbox row is stale", which wrongly closed four live SentinelOne rows. The recorded
    # slug has to come FIRST, and it has to come from the file rather than a constant:
    # asserting against a hardcoded copy would pass with the lookup deleted.
    sl = portal_boards("https://www.sentinelone.com/jobs/?gh_jid=7260141299")
    check(sl[:1] == ["sentinellabs"],
          f"portals.yml must yield sentinellabs first for sentinelone.com, got {sl}")
    # An ATS host identifies the vendor, not the employer. Reading it as identity would
    # match every Greenhouse-hosted entry in the file and return someone else's slug.
    check(portal_boards("https://job-boards.greenhouse.io/cresta/jobs/5055750430") == [],
          "an ATS host must yield no portals identity")
    # A company that is not in the file must return nothing rather than a near match, so
    # the hostname guesses still run and the stale verdict stays reachable for a board
    # that genuinely retired (Unity's did, 2026-07-27, four slugs all 404).
    check(portal_boards("https://careers.no-such-company-exists-here.com/j/1") == [],
          "an unknown company must yield no slug")
    # Every entry in the file must reach the index. Counted from the file itself rather
    # than against a fixed floor, so the guard is exact for any fixture and a parse that
    # silently drops entries cannot pass by staying above an arbitrary number.
    _declared = len(re.findall(r"^  - name:", open(portals_path(), encoding="utf-8").read(),
                               re.M))
    check(_declared > 0 and len(portals_index()) == _declared,
          f"portals.yml parsed to {len(portals_index())} of {_declared} entries; "
          f"the parse is broken")
    # The call site, not just the lookup. Only `sentinellabs` exists in this fake world
    # and the posting page names no ATS, which is EXACTLY the shape that produced the
    # false stale verdict: without the portals lookup, resolve() reaches the same fake
    # and answers stale_ats instead of a live req.
    r = with_fetch(_fake_gh("sentinellabs"),
                   "https://www.sentinelone.com/jobs/?gh_jid=7260141299")
    check(r.get("live") is True and r.get("org") == "sentinellabs",
          f"the recorded slug must resolve the req: {r.get('live')} / {r.get('org')} / "
          f"{r.get('note')}")
    check(not r.get("stale_ats"), "a resolvable req must never be reported as a stale ATS")
    # The stale verdict is REAL and must survive: Unity's Greenhouse board retired
    # 2026-07-27 and four slugs all 404. Here no board exists, portals.yml knows nothing
    # about the company, and the page names no ATS. That row genuinely cannot resolve.
    #
    # The `?gh_jid=` in the URL is load-bearing now rather than incidental. "This company
    # no longer uses Greenhouse" is a PRUNING verdict, and the only thing that can carry
    # it is the company's own declaration that the id was a Greenhouse id to begin with.
    r = with_fetch(_fake_gh(None),
                   "https://careers.no-such-company-exists-here.com/jobs/?gh_jid=1194374")
    check(r.get("stale_ats") is True and r.get("live") is None,
          f"a company that truly left Greenhouse must still be called stale: {r.get('note')}")
    # The other half of that rule, in the same dead world with the same page: an id we
    # merely INFERRED from a path. Nothing here ever said Greenhouse, so there is no
    # basis for a verdict about Greenhouse, least of all the one that prunes the row.
    # This is the SentinelOne shape with portals.yml unable to help: a real board under
    # a slug no hostname guess reaches looks identical to no board at all.
    r = with_fetch(_fake_gh(None),
                   "https://careers.no-such-company-exists-here.com/job/1194374/x")
    check(not r.get("stale_ats") and r.get("live") is None,
          f"an inferred id must never support the stale-ATS pruning verdict: "
          f"stale={r.get('stale_ats')} live={r.get('live')} note={r.get('note')}")
    # A board that exists under the guessed slug but belongs to SOMEBODY ELSE. Measured
    # on 2026-09-20: a live Disney posting answering HTTP 200 was resolved CLOSED,
    # because the Greenhouse board "disney" exists, every Radancy id 404s inside it, and
    # "the board exists" was accepted as proof the 404 meant the job had gone.
    r = with_fetch(_fake_gh_named("disney"),
                   "https://www.disneycareers.com/en/job/burbank/tech-artist/391/90414256275")
    check(r.get("live") is not False,
          f"a board that never links back to the host must not close a row: "
          f"live={r.get('live')} ats={r.get('ats')} note={r.get('note')}")
    # ...and the same shape must still CLOSE when the board really is the company's, or
    # the fix would have bought safety by making the resolver useless. This is the Riot
    # shape, and Airbnb, Coinbase and Samsara are identical: 100% of their postings link
    # back to the host, while the disney board links back to none.
    r = with_fetch(_fake_gh_named("riotgames", backlink_host="www.riotgames.com"),
                   "https://www.riotgames.com/en/work-with-us/job/8372403/principal-swe")
    check(r.get("live") is False and r.get("ats") == "greenhouse",
          f"a board that links back to the host must still close: live={r.get('live')} "
          f"ats={r.get('ats')} note={r.get('note')}")
    # The predicate on its own, including the case host_keys() has to get right: a board
    # whose postings live on the ATS host carries no employer identity to match.
    check(board_owns_host(json.dumps({"jobs": [{"absolute_url": "https://careers.airbnb.com/x"}]}),
                          "https://careers.airbnb.com/positions/6631030/"),
          "a backlink to the same company must be recognised across host noise")
    check(not board_owns_host(
        json.dumps({"jobs": [{"absolute_url": "https://job-boards.greenhouse.io/disney/jobs/1"}]}),
        "https://www.disneycareers.com/en/job/x/391/90414256275"),
        "an ATS-hosted backlink names the vendor, not the employer, and must not count")
    for junk in ("", "not json", "[]", json.dumps({"jobs": "nope"}), None):
        check(board_owns_host(junk, "https://careers.airbnb.com/positions/1/") is False,
              f"an unreadable listing must be False, not an exception: {junk!r}")
    # 410 as well as 404. The ambiguity is a property of the evidence, not of the status,
    # so the stronger "permanently gone" code must clear the same bar.
    r = with_fetch(_fake_gh_split({"disney": 410}, listing_ok=("disney",)),
                   "https://www.disneycareers.com/en/job/burbank/tech-artist/391/90414256275")
    check(r.get("live") is not False,
          f"410 must clear the same ownership bar as 404: live={r.get('live')} "
          f"note={r.get('note')}")
    # The status and the board-exists proof came from DIFFERENT boards. The correct
    # candidate times out, a wrong candidate 404s, and the correct candidate's listing
    # answers 200: three unrelated requests used to assemble into one confident closure.
    # The id is declared here, so this is not caught by the ownership rule above.
    r = with_fetch(_fake_gh_split({"acme-corp": 503, "acmecorp": 404},
                                  listing_ok=("acme-corp",),
                                  backlink_host="careers.acme-corp.com"),
                   "https://careers.acme-corp.com/jobs/?gh_jid=1194374")
    check(r.get("live") is None,
          f"a 404 from one candidate and a 200 listing from another must not combine into "
          f"a closure: live={r.get('live')} note={r.get('note')}")
    # A greenhouse.io address riding inside a query parameter is not a Greenhouse host.
    # Unanchored, this matched the direct-URL pattern and inherited the one confidence
    # level in the function that closes a row on a 404 with no further questions.
    r = with_fetch(_fake_gh_split({}),
                   "https://careers.example-co.com/apply"
                   "?next=https://boards.greenhouse.io/acme/jobs/1194374")
    check(r.get("live") is not False,
          f"a greenhouse.io link inside a parameter must not be read as the host: "
          f"live={r.get('live')} ats={r.get('ats')} note={r.get('note')}")
    # A LABEL boundary, not a suffix. `notgreenhouse.io` ends with "greenhouse.io" and
    # would otherwise reach the branch that closes a row on a 404 without asking anything
    # further. Anchoring to the host was the earlier fix; this is the same rule finer.
    r = with_fetch(_fake_gh_split({"acme": 404}, listing_ok=("acme",)),
                   "https://notgreenhouse.io/acme/jobs/1194374")
    check(r.get("live") is not False,
          f"a host merely ENDING in greenhouse.io is not Greenhouse: live={r.get('live')} "
          f"ats={r.get('ats')} note={r.get('note')}")
    # ...and a real subdomain still is.
    r = with_fetch(_fake_gh_split({"acme": 404}, listing_ok=("acme",)),
                   "https://boards.greenhouse.io/acme/jobs/1194374")
    check(r.get("ats") == "greenhouse" and r.get("live") is False,
          f"a real greenhouse.io subdomain must still close on a 404: {r.get('ats')} "
          f"{r.get('live')}")
    # Finding a job is not finding THIS job. When the slug and the id were both inferred,
    # a 200 whose record names a different employer is a collision, not a match.
    other = json.dumps({"title": "Somebody Else's Job", "location": {"name": "Remote"},
                        "content": "", "absolute_url": "https://jobs.other-co.com/job/1194374"})
    r = with_fetch(_fake_gh("acme", body=other), "https://careers.acme.com/job/1194374/x")
    check(r.get("live") is not True,
          f"a record naming another employer must not resolve this URL: live={r.get('live')} "
          f"title={r.get('title')}")
    mine = json.dumps({"title": "The Right Job", "location": {"name": "Remote"},
                       "content": "", "absolute_url": "https://careers.acme.com/job/1194374/x"})
    r = with_fetch(_fake_gh("acme", body=mine), "https://careers.acme.com/job/1194374/x")
    check(r.get("live") is True and r.get("title") == "The Right Job",
          f"a record that names this employer must still resolve: live={r.get('live')} "
          f"title={r.get('title')}")

    # ── Eightfold: provenance decides closure authority, same rule as a job id ──
    # The tenant `domain` is not derivable from the hostname. Netflix is its own proof
    # (netflix.NET serves netflix.COM) and anywhere.eightfold.ai publishes
    # volkscience.com. A generic adapter that kept the old unresolved(st) would turn a
    # wrong-tenant 404 into CLOSED, which is the defect this file spent the day removing.
    def _gone(*a, **k):
        return 404, ""

    r = with_fetch(_gone, "https://jobs.some-new-tenant.com/careers/job/100112222")
    check(r.get("live") is None and r.get("ats") == "eightfold",
          f"a DERIVED Eightfold domain must never close a row: live={r.get('live')} "
          f"ats={r.get('ats')} note={r.get('note')}")
    r = with_fetch(_gone, "https://jobs.nvidia.com/careers/job/824350365339")
    check(r.get("live") is False,
          f"a RECORDED Eightfold tenant keeps its closure authority: live={r.get('live')}")
    r = with_fetch(_gone,
                   "https://jobs.some-new-tenant.com/careers/job/100112222?domain=acme.io")
    check(r.get("live") is False,
          f"a domain the link itself declares is evidence too: live={r.get('live')}")
    # WHICH url was requested, asserted. Every fake above answers whatever it is asked,
    # so a wrong host or a wrong domain parameter is invisible to all of them: the
    # derivation could be broken in either direction and the cases above stay green.
    seen = []

    def _record(url, *a, **k):
        seen.append(url)
        return 404, ""

    with_fetch(_record, "https://jobs.nvidia.com/careers/job/824350365339-senior-swe")
    check(seen[:1] == ["https://jobs.nvidia.com/api/apply/v2/jobs/824350365339"
                       "?domain=nvidia.com"],
          f"the apply endpoint must be built from the host and the RECORDED domain, "
          f"not guessed: {seen[:1]}")
    # A page that DOES name greenhouse.io in a shape this parser cannot read is not a
    # departure from the ATS, and inferring one from "the slug match failed" retires a row
    # that may still be live. Both pages below name greenhouse.io and yield NO slug, which
    # is the difference the check has to be able to see.
    for page in ('<script src="https://boards.greenhouse.io/embed/job_board/js"></script>',
                 '<a href="https://www.greenhouse.io/privacy-policy">Powered by</a>'):
        r = with_fetch(_fake_gh(None, page=page),
                       "https://careers.no-such-company-exists-here.com/job/1194374/x")
        check(discover_board(page) is None and not r.get("stale_ats"),
              f"a page naming greenhouse.io with no readable slug is not a stale ATS: "
              f"{r.get('note')}")

    # ── BUG 4: the standard embed snippet ────────────────────────────────
    # This is the snippet Greenhouse itself documents. The old pattern knew only
    # `embed/job_board?for=`, so against `/js?for=` its optional group failed and
    # ([\w-]+) captured the word "embed" instead of the slug.
    check(discover_board(
        '<script src="https://boards.greenhouse.io/embed/job_board/js?for=sentinellabs">'
        '</script>') == "sentinellabs", "the /js?for= embed snippet must yield its slug")
    check(discover_board(
        '<script src="https://boards.greenhouse.io/embed/job_board?for=acmeco"></script>'
        ) == "acmeco", "the legacy embed?for= snippet must still yield its slug")
    check(discover_board('<a href="https://job-boards.greenhouse.io/acmeco/jobs/12">x</a>'
                         ) == "acmeco", "a plain board link must yield its slug")
    # A greenhouse.io URL with no slug in it at all must return None rather than a path
    # word: probing a board named "embed" wastes a request AND reads as a discovery.
    check(discover_board('<script src="https://boards.greenhouse.io/embed/job_board/js">'
                         '</script>') is None, "a slugless embed URL must yield nothing")
    check(discover_board("<html>no ats here</html>") is None,
          "a page with no Greenhouse must yield nothing")
    # The call site. Every guessed slug 404s and the page carries the standard snippet,
    # so discovery is the only route to the req. Reading "embed" as the slug here is what
    # turned a live posting into "no valid board".
    r = with_fetch(_fake_gh("acmeco", page='<script src="https://boards.greenhouse.io'
                                           '/embed/job_board/js?for=acmeco"></script>'),
                   "https://careers.no-such-company-exists-here.com/job/1194374/x")
    check(r.get("live") is True and r.get("discovered_board") == "acmeco",
          f"the embedded board must be discovered and used: {r.get('note')}")

    # ── BUG 7: the discovered-board path dropped offices[] and the remote metadata ──
    # The direct Greenhouse branch folds both in; this one built its own result out of
    # location.name and nothing else. A req reading "United States" with offices[]
    # naming Los Angeles and remote metadata "Yes" came back non-remote and outside the
    # commute ceiling, and the gate failing in the TOO STRICT direction discards a
    # reachable role with no error, no warning and no row.
    GH_EMBED_PAGE = ('<script src="https://boards.greenhouse.io'
                     '/embed/job_board/js?for=acmeco"></script>')
    r = with_fetch(_fake_gh("acmeco", page=GH_EMBED_PAGE, body=_GH_HIDDEN_LOC),
                   "https://careers.no-such-company-exists-here.com/job/1194374/x")
    check(r.get("discovered_board") == "acmeco",
          f"the hidden-location case must still reach the discovered board: {r.get('note')}")
    check("Los Angeles, CA" in (r.get("location") or ""),
          f"discovered board dropped offices[]: {r.get('location')!r}")
    check("Remote" in (r.get("location") or ""),
          f"discovered board dropped the remote metadata: {r.get('location')!r}")
    check(r.get("remote_eligible") == "Yes" and r.get("remote_txt") is True,
          f"discovered board dropped remote eligibility: {r.get('remote_eligible')!r} / "
          f"{r.get('remote_txt')!r}")
    check(r.get("offices") == ["Los Angeles, CA"],
          f"discovered board returned no offices[]: {r.get('offices')!r}")
    # The property worth keeping rather than the symptom: ONE record builder, so the two
    # paths cannot answer differently about the same posting again. Compared field by
    # field with the discovery-only keys removed.
    direct = with_fetch(_fake_gh("acmeco", body=_GH_HIDDEN_LOC),
                        "https://job-boards.greenhouse.io/acmeco/jobs/1194374")
    disc_only = {k: v for k, v in r.items() if k != "discovered_board"}
    check(direct.get("live") is True and disc_only == direct,
          f"the direct and discovered paths disagree about one posting:\n"
          f"      direct    {direct}\n      discovered {disc_only}")

    # ── BUG 3: the SmartRecruiters /postings/ form ───────────────────────
    check(smartrecruiters_ref(
        "https://jobs.smartrecruiters.com/Experian/postings/757675447924470")
        == ("Experian", ["757675447924470"]), "the /postings/ form must parse")
    # Not numeric, on purpose: nothing in the resolver may assume the id is digits.
    check(smartrecruiters_ref(
        "https://jobs.smartrecruiters.com/Acme/postings/AB12CD34")
        == ("Acme", ["AB12CD34"]), "a non-numeric id must parse")
    # {id}-{title-slug}: the whole token first, the pre-dash part as the fallback.
    check(smartrecruiters_ref(
        "https://jobs.smartrecruiters.com/NBCUniversal3/794330812622252-sr-engineer")
        == ("NBCUniversal3", ["794330812622252-sr-engineer", "794330812622252"]),
        "the {id}-{slug} form must try both readings")
    check(smartrecruiters_ref("https://jobs.lever.co/magnopus/abc") is None,
          "a non-SmartRecruiters host must not parse as one")

    # ── BUG 2: the Ashby board-page fallback ─────────────────────────────
    # The posting API is opt-in; whatnot answers 404 while its board serves 132 postings.
    # Reading the page is the only way to tell that apart from a dead org.
    got = ashby_from_page(_ASHBY_PAGE, "whatnot",
                          "e8760e88-1ecc-0bb9-564e-a726f5e7f568")
    check(bool(got) and got.get("live") is True, "the detail page must resolve as live")
    check(bool(got) and got.get("title") == "AI Tooling Engineer",
          f"title from the page: {(got or {}).get('title')!r}")
    # The reachable location is the SECONDARY one here, which is the failure every
    # adapter in this file has had at least once: primary reads Bay Area and auto-skips.
    check(bool(got) and "Los Angeles, CA" in (got.get("location") or ""),
          f"secondary locations dropped: {(got or {}).get('location')!r}")
    check(bool(got) and "eval tooling" in (got.get("jd") or ""),
          f"jd not unescaped: {((got or {}).get('jd') or '')[:60]!r}")
    check(bool(got) and got.get("comp_summary") == "$200K - $260K",
          "the K-formatted band must survive verbatim; PAY does not match it")
    # ...and must ALSO reach `pay`, which is the field eval-prep judges comp on. Left in
    # K-notation it reads downstream as "no band posted" for a posting that states one.
    check(bool(got) and got.get("pay") == ["$200,000 - $260,000"],
          f"K-notation band did not reach pay: {(got or {}).get('pay')}")
    # At the CALL SITE, not only in the shared reader: a Canadian band on the page used to
    # reach pay as US dollars, because k_band() reads any `$`.
    got = ashby_from_page(_ASHBY_PAGE.replace("$200K - $260K", "CA$138K - CA$189K"),
                          "whatnot", "e8760e88-1ecc-0bb9-564e-a726f5e7f568")
    check(bool(got) and got.get("pay") == [] and "CA$" in (got.get("comp_summary") or ""),
          f"a CAD band on the page must stay out of pay: {(got or {}).get('pay')}")
    # With BOTH summaries on the page, pay comes from the plainer one and comp_summary
    # keeps the tier one, the only one that says "Offers Equity". The API path already
    # did this; the page path kept the plainer text, and eval-prep reads comp_summary
    # for the basis, so a sub-floor hourly band read as total (Codex P1, PR 14).
    got = ashby_from_page(_ASHBY_PAGE.replace(
        '"scrapeableCompensationSalarySummary":"$200K - $260K"',
        '"scrapeableCompensationSalarySummary":"$45 - $60 per hour",'
        '"compensationTierSummary":"$45 \u2013 $60 per hour \u2022 Offers Equity"'),
        "whatnot", "e8760e88-1ecc-0bb9-564e-a726f5e7f568")
    check(bool(got) and "Offers Equity" in (got.get("comp_summary") or "")
          and got.get("pay") == ["$45 - $60 per hour"],
          f"the page path must keep the tier summary: {(got or {}).get('comp_summary')!r} "
          f"/ {(got or {}).get('pay')}")
    check(k_band("$200K \u2013 $260K \u2022 Offers Equity")
          == "$200,000 \u2013 $260,000 \u2022 Offers Equity",
          "the en-dash summary form must expand too")
    # Anything that is not the K shape is left exactly as it is. Guessing at a band is
    # the one error this cannot afford: comp is scored against a hard floor.
    check(k_band("$132,000 - $182,000") == "$132,000 - $182,000",
          "a full-dollar band must pass through untouched")
    check(k_band("$39.54 - $73.16 an hour") == "$39.54 - $73.16 an hour",
          "an hourly rate must pass through untouched")
    # A body that states a second, foreign-currency band keeps only the US one.
    got = pays("USD Salary Range: $160,000 - $210,000 CAD Salary Range: C$225,000 - C$285,000")
    check(got == ["$160,000 - $210,000"], f"a C$ band must not read as US dollars: {got}")
    check(pays("CA$138,000 - CA$189,000 or A$150,000") == [],
          "CA$ and A$ figures are not US dollars")
    # A trailing currency CODE is the other spelling (seen 2026-11-09).
    got = pays("The base salary range for this role is $250,000 - $280,000 CAD, plus equity.")
    check(got == [], f"a band followed by CAD is not US dollars: {got}")
    got = pays("Salary: $180,000 - $200,000 USD. In the UK the range is £120,000 - £140,000 GBP.")
    check(got == ["$180,000 - $200,000"], f"a USD band keeps beside a GBP one: {got}")
    # A Canadian headline band with US bands only in the per-location tiers (Cohere).
    def _tier(title, lo, hi, cur):
        return {"title": title, "tierSummary": f"Base Salary {cur} {lo}-{hi}", "components": [
            {"compensationType": "EquityPercentage"},
            {"compensationType": "Salary", "minValue": lo, "maxValue": hi,
             "currencyCode": cur, "interval": "1 YEAR"}]}
    _coh = {"compensationTierSummary": "CA$250K – CA$535K • Offers Equity • Multiple Ranges",
            "summaryComponents": [{"compensationType": "Salary", "minValue": 250000,
                                   "maxValue": 535000, "currencyCode": "CAD", "interval": "1 YEAR"}],
            "compensationTiers": [_tier("Canada", 250000, 460000, "CAD"),
                                  _tier("USA - California, New York and Washington", 205000, 380000, "USD"),
                                  _tier("USA - All Other States", 175000, 325000, "USD")]}
    got, lab = ashby_us_tier(_coh, home="California")
    check(len(got) == 1 and "205,000" in got[0] and "380,000" in got[0] and "California" in lab,
          f"the home-state US tier must win: {got} / {lab}")
    got, _ = ashby_us_tier(_coh, home="Texas")
    check(len(got) == 2, f"with no named tier every US tier speaks, never a CAD one: {got}")
    _geo = {"compensationTiers": [_tier("Canada - California team", 300000, 400000, "USD"),
                                  _tier("USA - California", 205000, 380000, "USD")]}
    got, _ = ashby_us_tier(_geo, home="California")
    check(got and "205,000" in got[0], f"a US-named tier beats a USD one abroad: {got}")
    _eq = {"compensationTiers": [{"title": "USA", "tierSummary": "", "components": [
        {"compensationType": "Salary", "minValue": 45, "maxValue": 60, "currencyCode": "USD",
         "interval": "1 HOUR"}, {"compensationType": "EquityPercentage"}]}]}
    _, lab = ashby_us_tier(_eq, home="California")
    check("equity" in (lab or "").lower(), f"tier-component equity must reach the label: {lab}")
    got, summ = ashby_pay(_coh)
    check(got and all("CA" not in g for g in got) and "Offers Equity" in (summ or ""),
          f"ashby_pay must fall through to the US tiers and keep the equity words: {got} / {summ}")
    # An amount is five DIGITS: a stipend is not pay, and must not outrank the ATS band.
    check(pays("a $2,000 learning stipend and a $500 wellness stipend") == [],
          "a four-digit figure is not a pay band")
    got = prefer_structured(pays("$2,000 learning stipend"), ["$200,000 - $350,000"], True)
    check(got == ["$200,000 - $350,000"], f"a stipend must not outrank the structured band: {got}")
    got = pays("Base salary range between $229,200.00 - $319,500.00 USD")
    check(got == ["$229,200.00 - $319,500.00"], f"a band written with cents is one band: {got}")
    check(pays("USA, CA, Santa Monica - 154,200.00 - 208,600.00 USD annually")
          == ["154,200.00 - 208,600.00 USD"], "Amazon's currency-after-the-range band is pay")
    check(pays("Total compensation: 35,000 - 40,000 USD per month") == []
          and pays("Salary 35,000 - 40,000 USD monthly") == [],
          "a currency-after range that names a month is not an annual band")
    check(pays("$1,250,000") == ["$1,250,000"] and pays("$185000 - $240000") == ["$185000 - $240000"],
          "a seven-figure amount and an uncommaed band still read")
    # A figure that states its own non-pay purpose is not pay, on either side of it...
    for txt in ("a $10,000 signing bonus", "$50,000 relocation package", "a $1,250,000 equity grant",
                "We raised $80,000,000 in 2025", "sign-on bonus of $25,000", "up to $15,000 in tuition",
                "Relocation: $40,000"):
        check(pays(txt) == [], f"a non-salary figure must not read as pay: {txt!r} -> {pays(txt)}")
    # ...and nothing beside a band takes the band with it.
    for txt, want in (("Base salary $150,000 - $200,000 plus bonus and equity", ["$150,000 - $200,000"]),
                      ("$180,000 - $245,000 + equity + benefits", ["$180,000 - $245,000"]),
                      ("A $20,000 signing bonus. Salary: $195,000 - $250,000.", ["$195,000 - $250,000"]),
                      ("Pay range $160,000 - $210,000 USD; eligible for annual bonus", ["$160,000 - $210,000"])):
        got = pays(txt)
        check(got == want, f"a band beside other money must survive alone: {txt!r} -> {got}")
    got = prefer_structured(pays("$10,000 signing bonus"), ["$200,000 - $350,000"], True)
    check(got == ["$200,000 - $350,000"], f"a signing bonus must not outrank the structured band: {got}")
    # Round 2 (Codex): a LABELLED band survives whatever the next paragraph says, and a
    # purpose reached through several linking words still disqualifies.
    for txt in ("<p>Salary $180,000 - $220,000</p><p>Stock grants vest annually.</p>",
                "Salary $180,000 - $220,000 grant-funded position",
                "Salary $180,000 - $220,000. Referral program available.",
                "Salary $180,000 - $220,000 RSUs also provided"):
        got = pays(clean(txt))
        check(got == ["$180,000 - $220,000"], f"a labelled band must survive what follows it: {txt!r} -> {got}")
    # A salary word nearby does not rescue a figure whose own purpose sits against it.
    for txt in ("Compensation includes a $20,000 signing bonus",
                "pay transparency: we offer a $5,000,000 equity pool",
                "base of operations $100,000 grant", "A $185,000 RSU grant"):
        check(pays(txt) == [], f"a label must not rescue a purpose figure: {txt!r} -> {pays(txt)}")
    # ...while labelled figures with no purpose of their own stay pay, and the label is reported.
    for txt, want in (("Salary $185,000 (plus signing bonus)", ["$185,000"]),
                      ("Total target cash $250,000 including bonus", ["$250,000"]),
                      ("monthly stipend of $500. Base salary $195,000", ["$195,000"])):
        check(pays(txt) == want, f"a labelled figure must stay pay: {txt!r} -> {pays(txt)}")
    check(pay_hits("Base salary $150,000 - $200,000") == [("$150,000 - $200,000", True)]
          and pay_hits("Up to $150,000 - $200,000") == [("$150,000 - $200,000", False)],
          "pay_hits must report whether a salary word labels the figure")
    for txt in ("Our annual budget is $500,000", "A signing bonus of up to $50,000",
                "Relocation assistance of about $40,000"):
        check(pays(txt) == [], f"a purpose through linking words must disqualify: {txt!r} -> {pays(txt)}")
    # One field, two ranges: the segment naming this posting's place, never a merged span.
    got = greenhouse_meta_pay({"salary": "Los Angeles $150,000 - $180,000; New York $200,000 - $250,000"},
                              "Los Angeles, CA")
    check(got[0] == ["$150,000 - $180,000"], f"the segment naming this place must win: {got}")
    got = greenhouse_meta_pay({"salary": "Los Angeles $150,000 - $180,000; New York $200,000 - $250,000"},
                              "Remote")
    check(got[0] == [], f"two segments with no way to choose stay unread: {got}")
    # A lone band that names ANOTHER place is that place's band.
    for meta in ({"salary london": "$150,000 - $180,000"},
                 {"location range 1": "(Seattle Only) Base salary range between $250,000 - $350,000"}):
        got = greenhouse_meta_pay(meta, "Los Angeles, CA")
        check(got[0] == [], f"another place's band must not be this posting's: {meta} -> {got}")
    check(greenhouse_meta_pay({"salary range": "$180,000 - $220,000"}, "Los Angeles, CA")[0]
          == ["$180,000 - $220,000"], "a lone unqualified salary field is the band")
    # Real field spellings are read; a band qualified only by a STATE is left for a person,
    # by design since round 4 (state equivalence let "(San Francisco, CA)" claim LA).
    for meta, want in (({"pay transparency range": "$180,000 - $220,000"}, ["$180,000 - $220,000"]),
                       ({"us salary range": "$180,000 - $220,000"}, ["$180,000 - $220,000"]),
                       ({"salary": "Los Angeles: $180,000 - $220,000; New York: $200,000 - $250,000"},
                        ["$180,000 - $220,000"]),
                       ({"salary range (ca)": "$180,000 - $220,000"}, []),
                       ({"salary": "California: $180,000 - $220,000"}, []),
                       ({"salary": "San Francisco, CA: $150,000 - $200,000"}, []),
                       ({"salary": "(San Francisco, CA): $150,000 - $200,000"}, [])):
        got = greenhouse_meta_pay(meta, "Los Angeles, CA")[0]
        check(got == want, f"a field is read only for its own city: {meta} -> {got}, want {want}")
    got = greenhouse_meta_pay({"salary range": "$180,000 - $220,000 for New York"}, "York, PA")[0]
    check(got == [], f"'York' must not claim New York's band: {got}")
    # Round 3: a lowercase place is still a place, pay wording is not, and a comma between
    # two labelled bands is a boundary.
    rec = greenhouse_record({"title": "x", "content": "The range for this role is $180,000 - $220,000.",
                             "location": {"name": "Los Angeles, CA"},
                             "metadata": [{"name": "Salary", "value": "seattle: $300,000 - $400,000"}]}, "acme")
    check(rec["pay"] == ["$180,000 - $220,000"],
          f"a lowercase other-place field must not displace the body's labelled band: {rec['pay']}")
    check(greenhouse_meta_pay({"salary": "Estimated $180,000 - $220,000"}, "Los Angeles, CA")[0]
          == ["$180,000 - $220,000"], "pay wording must not read as a place")
    got = greenhouse_meta_pay({"salary": "Los Angeles $150,000 - $180,000, New York $200,000 - $250,000"},
                              "Los Angeles, CA | New York, NY")
    check(got[0] == [], f"two places' bands for a two-place posting must stay unread, never merged: {got}")
    got = greenhouse_meta_pay({"salary": "Los Angeles: $150,000 - $180,000, New York: $200,000 - $250,000"},
                              "Los Angeles, CA")
    check(got[0] == ["$150,000 - $180,000"], f"a comma between labelled bands is a boundary: {got}")
    # The purpose noun after a figure names what the figure IS only if nothing says otherwise.
    check(pays("Salary $180,000 RSU eligible") == ["$180,000"], "'RSU eligible' is not what the figure is")
    check(pays("Salary 180,000 USD - 220,000 USD stock grants are additional") == ["180,000 USD - 220,000 USD"],
          "a labelled USD-suffix range is a range")
    check(pays("We offer $30,000 - $50,000 signing bonus") == [], "an unlabelled bonus range is not pay")
    # Round 5: a city and its state stay one qualifier, in or out of parentheses.
    for v in ("Los Angeles, CA: $150,000 - $200,000", "(Los Angeles, CA: $150,000 - $200,000)",
              "Los Angeles, CA: $150,000 - $200,000, New York, NY: $200,000 - $250,000"):
        got = greenhouse_meta_pay({"salary range": v}, "Los Angeles, CA")[0]
        check(got == ["$150,000 - $200,000"], f"'City, ST: band' must read as that city's band: {v!r} -> {got}")
    # Round 4: "range" alone is not a pay label, and an exception after a two-word purpose holds.
    for txt in ("Bonus range: $30,000 - $50,000", "Budget range: $150,000 - $200,000"):
        check(pays(txt) == [], f"a purpose range must not pass as pay: {txt!r} -> {pays(txt)}")
    check(pays("$150,000 - $200,000 equity grant available") == ["$150,000 - $200,000"],
          "'equity grant available' describes the role, not the figure")
    # Round 4: a qualifier names PLACES, any of which may be this posting's.
    for v, want in (("Tier 1 (SF, NYC): $180,000 - $220,000", []),
                    ("California and New York: $150,000 - $200,000", []),
                    ("Los Angeles and New York: $150,000 - $200,000", ["$150,000 - $200,000"]),
                    ("US Zone 1: $150,000 - $200,000", ["$150,000 - $200,000"]),
                    ("Remote (US): $150,000 - $200,000", ["$150,000 - $200,000"]),
                    ("Zone A: $150,000 - $200,000; Zone B: $130,000 - $170,000", [])):
        got = greenhouse_meta_pay({"salary range": v}, "Los Angeles, CA")[0]
        check(got == want, f"place phrases must decide the band: {v!r} -> {got}, want {want}")
    # An unlabelled body figure does not hide a salary field.
    rec = greenhouse_record({"title": "x", "content": "Our annual budget is $500,000 for tooling.",
                             "location": {"name": "Los Angeles, CA"},
                             "metadata": [{"name": "Location Range 1", "value": "(Los Angeles Only) "
                                           "Base salary range between $229,200.00 - $319,500.00 USD"}]},
                            "riotgames")
    check(rec["pay"] == ["$229,200.00 - $319,500.00"],
          f"an unlabelled body figure must not hide the salary field: {rec['pay']}")
    # A band published only as Greenhouse metadata (Riot's "Location Range 1").
    _gh = {"title": "Staff ML Engineer", "content": "&lt;p&gt;No pay here.&lt;/p&gt;",
           "location": {"name": "Los Angeles, CA"},
           "metadata": [{"name": "Craft", "value": "Data"},
                        {"name": "Location Range 1", "value": "(Los Angeles Only) Base salary "
                         "range between $229,200.00 - $319,500.00 USD + incentive compensation"}]}
    rec = greenhouse_record(_gh, "riotgames")
    check(rec["pay"] == ["$229,200.00 - $319,500.00"] and "Base salary" in (rec["comp_summary"] or ""),
          f"a metadata band must reach pay and comp_summary: {rec['pay']} / {rec['comp_summary']}")
    # A bonus field is not a band; two location ranges are never merged into one span; the
    # range naming this posting's own place wins; a body band leaves metadata out entirely.
    got = greenhouse_meta_pay({"signing bonus": "$50,000 signing bonus"}, "Los Angeles, CA")
    check(got == ([], None), f"a bonus field must not become the band: {got}")
    two = {"location range 1": "(Seattle Only) Base salary range between $250,000.00 - $350,000.00",
           "location range 2": "(Los Angeles Only) Base salary range between $229,200.00 - $319,500.00"}
    got = greenhouse_meta_pay(two, "Los Angeles, USA")
    check(got[0] == ["$229,200.00 - $319,500.00"], f"the range naming this posting's place must win: {got}")
    got = greenhouse_meta_pay(two, "Remote")
    check(got[0] == [] and "Seattle" in (got[1] or "") and "Los Angeles" in (got[1] or ""),
          f"two ranges with no way to choose stay unread, never spanned: {got}")
    rec = greenhouse_record({**_gh, "content": "Base pay $180,000 - $220,000."}, "riotgames")
    check(rec["pay"] == ["$180,000 - $220,000"] and rec["comp_summary"] is None,
          f"a body band keeps metadata out of pay and comp_summary: {rec['pay']} / {rec['comp_summary']}")
    # ...while every spelling of a US dollar keeps its whole band.
    for txt in ("US$150,000 - US$200,000", "USD$150,000 - USD$200,000",
                "from$150,000 - $200,000", "Salary:$150,000 - $200,000"):
        got = pays(txt)
        check(len(got) == 1 and "150,000" in got[0] and "200,000" in got[0],
              f"a US band must survive the foreign mask: {txt!r} -> {got}")
    # A closed posting: 200, still has __appData, no `posting` key.
    check(ashby_from_page(_ASHBY_GONE, "whatnot", "e8760e88") is None,
          "a page with no posting object must yield nothing")
    # Wrong id on the page means the org redirected somewhere; not this req.
    check(ashby_from_page(_ASHBY_PAGE, "whatnot", "deadbeef-0000") is None,
          "a mismatched id must yield nothing")

    # The call site. A 404 from the opt-in API used to dead-end at "board not
    # retrievable", which blocks eval-prep from ever building a packet for the org.
    AID = "e8760e88-1ecc-0bb9-564e-a726f5e7f568"

    def _ashby_fetch(detail, board):
        def _f(url, *a, **k):
            if "api.ashbyhq.com" in url:
                return 404, ""                       # opt-in posting API, switched off
            return (200, board) if url.endswith("/whatnot") else (200, detail)
        return _f

    r = with_fetch(_ashby_fetch(_ASHBY_PAGE, ""), f"https://jobs.ashbyhq.com/whatnot/{AID}")
    check(r.get("live") is True and "Los Angeles, CA" in (r.get("location") or ""),
          f"the detail page must rescue a 404 from the opt-in API: {r.get('note')}")
    check(len(r.get("jd") or "") > 0, "the fallback must carry the JD, not just a title")
    # Absent from a board that DID parse is the same evidence the API path calls closed.
    other = ('<script>window.__appData = {"jobBoard":{"jobPostings":'
             '[{"id":"someone-else","title":"Other role","locationName":"Berlin"}]}};'
             '</script>')
    r = with_fetch(_ashby_fetch(_ASHBY_GONE, other), f"https://jobs.ashbyhq.com/whatnot/{AID}")
    check(r.get("live") is False, f"absent from a parsed board is closed: {r.get('note')}")
    # Neither page readable is "not checked". An unreadable board must never be reported
    # as an empty one: that is the confident negative this whole toolchain designs against.
    r = with_fetch(_ashby_fetch("", ""), f"https://jobs.ashbyhq.com/whatnot/{AID}")
    check(r.get("live") is None, f"two unreadable pages must stay unknown: {r.get('note')}")
    # The board ROW's summary is pay evidence under the same rules as the detail page: a
    # yearly USD band reaches pay, a Canadian one does not.
    # PAY keeps the summary's own en-dash, which eval-prep's MONEY reader is indifferent to.
    for summary, want in (("$197K – $246K • Offers Equity", ["$197,000 – $246,000"]),
                          ("CA$138K – CA$189K • Offers Equity", [])):
        row = ('<script>window.__appData = {"jobBoard":{"jobPostings":[{"id":"' + AID +
               '","title":"AI Tooling Engineer","locationName":"Remote",'
               '"compensationTierSummary":' + json.dumps(summary) + '}]}};</script>')
        r = with_fetch(_ashby_fetch(_ASHBY_GONE, row), f"https://jobs.ashbyhq.com/whatnot/{AID}")
        check(r.get("live") is True and r.get("embedded") and r.get("pay") == want,
              f"embedded board row {summary!r}: pay {r.get('pay')}, want {want}")

    # A company front end over a portals.yml Ashby board (elevenlabs.io/careers/<uuid>):
    # found opens the row, absent from a parsed board closes nothing, because the uuid
    # was read from the company's path rather than declared by Ashby.
    _front = [dict(label="Acme", base="Acme", keys={"acme"}, loose={"acme"}, slugs=[],
                   boards={"whatnot"}, workday=None, ashby=["whatnot"])]
    FRONT = f"https://careers.acme.com/careers/{AID}/ai-tooling-engineer"
    with mock.patch.object(sys.modules[__name__], "portals_index", lambda: _front):
        check(portal_ashby(FRONT) == "whatnot", f"front end maps to its board: {portal_ashby(FRONT)}")
        r = with_fetch(_ashby_fetch(_ASHBY_PAGE, ""), FRONT)
        check(r.get("live") is True, f"a front-end uuid found on the board is live: {r.get('note')}")
        r = with_fetch(_ashby_fetch(_ASHBY_GONE, other), FRONT)
        check(r.get("live") is None, f"a front-end uuid absent from the board must not close: {r}")
    check(ASHBY_ORG.findall("careers_url: https://jobs.ashbyhq.com/kraken.com/x") == ["kraken.com"],
          "a dotted Ashby org in portals.yml must be read whole")

    # ── BUG 5: a failure to READ is not a closure, and is not liveness either ──
    # Six branches ended `live=(st != 404)`, so a timeout (0), a 429, a 500 or a WAF 403
    # all came back live=True. A req certified live on a request that never completed is
    # then treated downstream as though a human had looked at it.
    check(unresolved(404) is False, "a 404 from an endpoint that answered is a closure")
    for st in (0, 401, 403, 429, 500, 503):
        check(unresolved(st) is None,
              f"HTTP {st} is a failed READ and must be unknown, not a liveness verdict")

    # The call sites, because the bug lived at the call site rather than in a parser.
    # One per transport shape: Lever (GET), Workable (GET), Netflix, SmartRecruiters and
    # SuccessFactors all shared the identical expression.
    for url, ats in (("https://jobs.lever.co/magnopus/3f63e800-a195-3071-ffbc-5586041c6472",
                      "lever"),
                     ("https://apply.workable.com/panorama-education/j/9200125A8B/",
                      "workable"),
                     ("https://explore.jobs.netflix.net/careers/job/712200781859-x",
                      "netflix"),
                     ("https://jobs.smartrecruiters.com/Experian/postings/757675447924470",
                      "smartrecruiters")):
        for st in (0, 429, 500):
            r = with_fetch(lambda *a, _s=st, **k: (_s, ""), url)
            check(r.get("ats") == ats and r.get("live") is None,
                  f"{ats}: HTTP {st} must be unknown, got live={r.get('live')}")
        r = with_fetch(lambda *a, **k: (404, ""), url)
        check(r.get("ats") == ats and r.get("live") is False,
              f"{ats}: a real 404 must still be a closure, got live={r.get('live')}")

    # ── BUG 7: a malformed HTTP 200 raised and took the whole batch with it ──────
    # Every direct adapter called json.loads on the response body unguarded, and the
    # main loop has no per-item handler, so one ATS or WAF answering 200 with HTML,
    # truncated JSON or an unexpected shape aborted the entire run before a single
    # result printed. Two properties are asserted per adapter, and the first matters
    # more than the second: resolve() must RETURN, and what it returns must be
    # live=None. A 200 that cannot be parsed is an unreadable response, not a live
    # posting. The malformed-200 case added last round covered workday_reslug() only,
    # which is the one path that already had a try/except.
    JUNK = [
        ("an HTML interstitial", "<html><body>Attention Required | Cloudflare</body></html>"),
        ("truncated JSON", '{"title": "Senior Engineer", "loca'),
        # Valid JSON, wrong shape. This one passes a bare try/except and then raises
        # AttributeError on the .get() a line later, so a guard that only catches the
        # parse still takes the run down.
        ("a bare null", "null"),
        ("a bare string", '"rate limited"'),
        ("an array where an object belongs", "[]"),
    ]
    for url, ats in (
        ("https://job-boards.greenhouse.io/cresta/jobs/5055750430", "greenhouse"),
        ("https://jobs.ashbyhq.com/deepgram/0f1db59b-b272-644c-af35-f84c91963e3b", "ashby"),
        ("https://jobs.lever.co/magnopus/3f63e800-a195-3071-ffbc-5586041c6472", "lever"),
        ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-CA-Remote/"
         "X_JR2391853", "workday"),
        ("https://explore.jobs.netflix.net/careers/job/712200781859-sr-ta", "netflix"),
        ("https://jobs.smartrecruiters.com/NBCUniversal3/794330812622252", "smartrecruiters"),
        ("https://apply.workable.com/panorama-education/j/9200125A8B/", "workable"),
        ("https://www.github.careers/careers-home/jobs/5537?lang=en-us", "github"),
    ):
        for label, junk in JUNK:
            try:
                r = with_fetch(lambda *a, _b=junk, **k: (200, _b), url)
            except Exception as e:
                check(False, f"{ats}: {label} at HTTP 200 RAISED {type(e).__name__}: {e}")
                continue
            check(r.get("live") is None,
                  f"{ats}: {label} at HTTP 200 must be unknown, got "
                  f"live={r.get('live')} / {str(r.get('note'))[:70]}")

    # Breezy's board is a bare ARRAY, so its shapes are the mirror image: an object is
    # the wrong shape there, and an array of non-objects crashes on the .get() inside
    # the match loop rather than on the parse.
    BREEZY = "https://rootstock-software.breezy.hr/p/fe71c039c890-agent-applied-ai-engineer"
    for label, junk in [("an HTML interstitial", "<html>WAF</html>"),
                        ("truncated JSON", '[{"id": "fe71c039c890", "name": "Eng'),
                        ("an object where an array belongs", '{"jobs": []}'),
                        ("an array of scalars", '["fe71c039c890", null, 3]')]:
        try:
            r = with_fetch(lambda *a, _b=junk, **k: (200, _b), BREEZY)
        except Exception as e:
            check(False, f"breezy: {label} at HTTP 200 RAISED {type(e).__name__}: {e}")
            continue
        check(r.get("live") is None,
              f"breezy: {label} at HTTP 200 must be unknown, got live={r.get('live')}")

    # Atlassian's board is a bare array too, and its closure branch is destructive, so it
    # gets the same junk, plus the case that matters most: a CLEAN board without the id
    # is a closure, and an EMPTY one is not.
    ATL = "https://www.atlassian.com/company/careers/details/26789"
    for label, junk in [("an HTML interstitial", "<html>WAF</html>"),
                        ("truncated JSON", '[{"id": 26789, "title": "Sen'),
                        ("an object where an array belongs", '{"jobs": []}'),
                        ("an array of scalars", '[26789, null]'),
                        ("an empty board", "[]")]:
        try:
            r = with_fetch(lambda *a, _b=junk, **k: (200, _b), ATL)
        except Exception as e:
            check(False, f"atlassian: {label} at HTTP 200 RAISED {type(e).__name__}: {e}")
            continue
        check(r.get("live") is None,
              f"atlassian: {label} at HTTP 200 must be unknown, got live={r.get('live')}")
    _atl_board = json.dumps([{"id": 26789, "title": "Senior ML Engineer, AI-Native Evaluation",
                              "locations": ["Seattle - United States -  Seattle, Washington",
                                            "Remote - Remote"],
                              "overview": "<p>Build evaluation frameworks.</p>"}])
    r = with_fetch(lambda *a, **k: (200, _atl_board), ATL)
    check(r.get("live") is True and r.get("title", "").startswith("Senior ML Engineer")
          and "Remote - Remote" in (r.get("location") or "") and r.get("remote_txt") is True,
          f"a listed Atlassian id must resolve with every location: {r.get('live')} / "
          f"{r.get('location')}")
    # Absence closes only on a board big enough to be the whole board: a one-record
    # answer that parses would otherwise close every row it omits.
    r = with_fetch(lambda *a, **k: (200, _atl_board),
                   "https://www.atlassian.com/company/careers/details/11111")
    check(r.get("live") is None,
          f"absence from a ONE-posting Atlassian board must not close a row: {r.get('live')}")
    _atl_full = json.loads(_atl_board) + [{"id": 30000 + i, "title": f"Role {i}",
                                           "locations": ["Remote - Remote"]}
                                          for i in range(ATLASSIAN_MIN_BOARD)]
    r = with_fetch(lambda *a, **k: (200, json.dumps(_atl_full)),
                   "https://www.atlassian.com/company/careers/details/11111")
    check(r.get("live") is False,
          f"an id absent from a full Atlassian board is closed: {r.get('live')}")
    # A bare "Remote - Remote" on a non-Americas portal is that region's remote option.
    _atl_apac = json.dumps(_atl_full[1:] + [{
        "id": 26850, "title": "Senior ML Engineer", "locations": ["Remote - Remote"],
        "portalJobPost": {"portalUrl": "https://careers-apac-atlassian.icims.com/jobs/26850/x/job"}}])
    r = with_fetch(lambda *a, **k: (200, _atl_apac),
                   "https://www.atlassian.com/company/careers/details/26850")
    check(r.get("location") == "Remote - APAC",
          f"an APAC-portal bare remote entry must name its region: {r.get('location')}")

    # Google careers: the posting lives in the page's ds:0 block, and Google answers 200
    # for everything, so the block's own status decides.
    GOOG = "https://www.google.com/about/careers/applications/jobs/results/121322999171652885-x"
    def _goog_page(data):
        return f"<html><script>AF_initDataCallback({{key: 'ds:0', hash: '1', data:{json.dumps(data)}, sideChannel: {{}}}});</script></html>"
    _rec = ["121322999171652885", "Senior Software Engineer, GenAI", "u",
            [None, "<ul><li>Build agentic prompts.</li></ul>"], [None, "<p>5 years.</p>"],
            "p", None, "Google", "en-US", [["Irvine, CA, USA", ["addr"], "Irvine", "92612", "CA", "US"]],
            [None, "<p>The US base salary range for this position is $174,000-$252,000.</p>"]]
    r = with_fetch(lambda *a, **k: (200, _goog_page([_rec])), GOOG)
    check(r.get("live") is True and r.get("location") == "Irvine, CA, USA" and r.get("pay"),
          f"google: a ds:0 posting must resolve with location and pay: {r}")
    r = with_fetch(lambda *a, **k: (200, _goog_page([5, None, [["ErrorDetails", ["cp.v1.e", 30]]]])), GOOG)
    check(r.get("live") is False, f"google: API NOT_FOUND (code 5) is a closure: {r.get('live')}")
    r = with_fetch(lambda *a, **k: (200, _goog_page([8, None, []])), GOOG)
    check(r.get("live") is None, f"google: any other API error code is unknown: {r.get('live')}")
    r = with_fetch(lambda *a, **k: (200, _goog_page([["999", "Other job"]])), GOOG)
    check(r.get("live") is None, f"google: a record for a different id is unknown: {r.get('live')}")
    r = with_fetch(lambda *a, **k: (200, "<html>WAF</html>"), GOOG)
    check(r.get("live") is None, f"google: a page with no ds:0 block is unknown: {r.get('live')}")

    # github.careers: absence closes a row only after the WHOLE board was read, measured
    # against the count the board's first page states.
    GH_URL = "https://www.github.careers/careers-home/jobs/5742"
    def _gh_rows(ids):
        return [{"data": {"req_id": str(i), "title": f"Role {i}"}} for i in ids]
    def _gh_pages(pages, total):
        def fake(url, *a, **k):
            n = int(re.search(r"page=(\d+)", url).group(1))
            rows = pages[n - 1] if n <= len(pages) else []
            env = {"jobs": rows}
            if total is not None:
                env["totalCount"] = total
            return 200, json.dumps(env)
        return fake
    r = with_fetch(_gh_pages([_gh_rows(range(5600, 5650)), _gh_rows(range(5650, 5673))], 73), GH_URL)
    check(r.get("live") is False,
          f"github: an id absent from a 73-of-73 read is closed: {r.get('live')} / {r.get('note')}")
    r = with_fetch(_gh_pages([_gh_rows(range(5600, 5650))], 73), GH_URL)
    check(r.get("live") is None,
          f"github: a board serving 50 of the 73 it claims must not close a row: {r.get('live')}")
    r = with_fetch(_gh_pages([_gh_rows(range(5600, 5623))], None), GH_URL)
    check(r.get("live") is None,
          f"github: with no stated count, an absence is not a closure: {r.get('live')}")
    r = with_fetch(_gh_pages([_gh_rows([5742, 5743])], 2), GH_URL)
    check(r.get("live") is True, f"github: a listed id still resolves live: {r.get('live')}")

    # board_absence() itself, one boundary per branch: the empty board, the size floor,
    # a read short of the board's own total, and a total the reader needs and was not given.
    for read, kw, want in ((0, {}, None), (1, {}, False),
                           (49, {"min_board": 50}, None), (50, {"min_board": 50}, False),
                           (72, {"total": 73}, None), (73, {"total": 73}, False),
                           (73, {"need_total": True}, None),
                           (73, {"total": 73, "need_total": True}, False)):
        v = board_absence("x", read, status=200, **kw)
        check(v["live"] is want and v["status"] == 200
              and ("= closed" in v["note"]) == (want is False),
              f"board_absence({read}, {kw}) must be live={want}: {v}")

    # board_fetch is single-flight: two threads asking for one board download it once.
    # The fake waits at a two-party barrier, so a second download would release it at once
    # and be counted; with the per-key lock the second caller waits and reads the cache.
    _calls, _bar = [], threading.Barrier(2, timeout=0.5)

    def _slow_board(url, *a, **k):
        _calls.append(url)
        try:
            _bar.wait()
        except threading.BrokenBarrierError:
            pass
        return 200, "[1]"
    _got = []
    with mock.patch.object(sys.modules[__name__], "fetch", _slow_board):
        _ts = [threading.Thread(target=lambda: _got.append(board_fetch(
                   "https://board.example/x", lambda b: jload(b, want=list))))
               for _ in range(2)]
        for _t in _ts:
            _t.start()
        for _t in _ts:
            _t.join()
    check(len(_calls) == 1 and _got == [(200, [1])] * 2,
          f"two threads must share one board download: {len(_calls)} fetches, {_got}")

    # ...and a well-formed 200 must still resolve, or the guard above has simply
    # broken every adapter into permanent silence, which no "unknown" verdict shows.
    GOOD_LEVER = json.dumps({"text": "Staff Agent Engineer",
                             "descriptionPlain": "Remote US. $220,000 - $260,000.",
                             "categories": {"location": "Remote - US",
                                            "allLocations": ["Remote - US"]}})
    r = with_fetch(lambda *a, **k: (200, GOOD_LEVER),
                   "https://jobs.lever.co/magnopus/3f63e800-a195-3071-ffbc-5586041c6472")
    check(r.get("live") is True and r.get("title") == "Staff Agent Engineer",
          f"a well-formed Lever 200 must still resolve: {r.get('live')} / {r.get('title')}")

    # ── Lever salaryRange: the band as DATA, absent from the body ────────────
    # Arcadia's Principal Agent AI Platform req, field shape as the live postings API
    # returned it on 2026-10-15: no figure anywhere in the description, the whole band in
    # salaryRange. The adapter read only the body and reported "no band".
    LEVER_URL = "https://jobs.lever.co/arcadia/cf126e76-a224-b8e1-96ad-f3e758aba042"

    def _lever(sr, body="Remote (USA). Build the agent platform."):
        return json.dumps({"text": "Principal Software Engineer - Agent AI Platform",
                           "descriptionPlain": body, "workplaceType": "remote",
                           "categories": {"location": "Remote (USA)",
                                          "allLocations": ["Remote (USA)"]},
                           "salaryRange": sr})
    YEAR = {"currency": "USD", "interval": "per-year-salary", "min": 250000, "max": 350000}
    r = with_fetch(lambda *a, **k: (200, _lever(YEAR)), LEVER_URL)
    check(r.get("pay") == ["$250,000 - $350,000"],
          f"Lever salaryRange must reach pay as a yearly band: {r.get('pay')}")
    check("per-year-salary" in (r.get("comp_summary") or ""),
          f"the summary must keep the interval: {r.get('comp_summary')!r}")
    # The body's own figure still wins, as on Ashby: eval-prep reads base-or-total from
    # the words around a figure the body prints, and a structured string is not in it.
    r = with_fetch(lambda *a, **k: (200, _lever(YEAR, "Base salary $260,000 - $300,000.")),
                   LEVER_URL)
    check(r.get("pay") == ["$260,000 - $300,000"],
          f"a band printed in the body must still come first: {r.get('pay')}")
    # ...except when the structured band was REFUSED. Its currency or interval is the
    # posting's own statement that the figures are not annual USD, and the body's copy of
    # them is no more annual for being prose (Codex, 2026-10-15; both inputs are its).
    MONTH = {"currency": "USD", "interval": "per-month-salary", "min": 35000, "max": 40000}
    r = with_fetch(lambda *a, **k: (200, _lever(MONTH, "Total compensation: $35,000 - $40,000 per month.")),
                   LEVER_URL)
    check(r.get("pay") == [], f"a monthly salaryRange must keep a body copy out of pay: {r.get('pay')}")
    CAD = {"currency": "CAD", "interval": "per-year-salary", "min": 200000, "max": 250000}
    r = with_fetch(lambda *a, **k: (200, _lever(CAD, "Base salary: CAD $200,000 - $250,000 per year.")),
                   LEVER_URL)
    check(r.get("pay") == [], f"a CAD salaryRange must keep a body copy out of pay: {r.get('pay')}")
    # Hourly is LABELLED, in eval-prep's HOURLY spelling, and never shaped like PAY: $45
    # read as a yearly figure is a wrong band, which is worse than none against a floor.
    r = with_fetch(lambda *a, **k: (200, _lever({"currency": "USD", "interval": "per-hour-wage",
                                                 "min": 45, "max": 60})), LEVER_URL)
    check(r.get("pay") == ["$45.00 - $60.00 per hour"],
          f"an hourly salaryRange must be labelled per hour: {r.get('pay')}")
    check(not any(PAY.search(p) for p in r.get("pay") or []),
          f"an hourly band must not be readable as a yearly figure: {r.get('pay')}")
    # Any other interval or currency reaches the summary and never `pay`.
    for sr, why in (({"currency": "USD", "interval": "per-month-salary",
                      "min": 35000, "max": 40000}, "a monthly band"),
                    ({"currency": "CAD", "interval": "per-year-salary",
                      "min": 200000, "max": 250000}, "a CAD band"),
                    ({"currency": "USD", "interval": "per-year-salary"}, "a range with no figures"),
                    (None, "no salaryRange at all")):
        r = with_fetch(lambda *a, **k: (200, _lever(sr)), LEVER_URL)
        check(r.get("live") is True and r.get("pay") == [],
              f"{why} must not become a yearly USD band: {r.get('pay')}")
    check("CAD" in (lever_pay({"currency": "CAD", "interval": "per-year-salary",
                               "min": 200000, "max": 250000})[1] or ""),
          "a non-USD band must still be labelled in the summary")

    # The WHOLE Lever posting is the body: the requirements in `lists` and the pay paragraph
    # in salaryDescriptionPlain were never read, so a band stated only there, and the words
    # that say whether it is base or total, never reached eval-prep.
    whole = json.dumps({"text": "Staff Agent Engineer", "descriptionPlain": "Build agents.",
                        "categories": {"location": "Remote (USA)"},
                        "lists": [{"text": "What You'll Bring",
                                   "content": "<li>8+ years building platforms</li>"}],
                        "salaryDescriptionPlain": "The OTE salary range for this role is "
                                                  "$210,000 - $230,000.",
                        "additionalPlain": "About Acme."})
    r = with_fetch(lambda *a, **k: (200, whole), LEVER_URL)
    check("8+ years building platforms" in (r.get("jd") or ""),
          f"Lever `lists` must reach the body: {(r.get('jd') or '')[:120]!r}")
    check(r.get("pay") == ["$210,000 - $230,000"] and "OTE" in (r.get("jd") or ""),
          f"salaryDescriptionPlain must reach the body with its basis words: {r.get('pay')}")

    # ── Ashby posting API: compensation requested and never read ─────────────
    # Shapes as the live API returned them on 2026-10-15. Ramp: the band only in the
    # structured Salary component, with a DECIMAL K in the summaries. OpenAI: an hourly
    # rate with a null scrapeable summary. Plus a CAD band and a monthly one, both real.
    def _ashby_api(org, comp, body="Build agent tooling."):
        jid = "a7fe83b2-c561-54b9-6b03-a312d80a6324"
        listing = json.dumps({"jobs": [{"id": jid, "title": "Staff Agent Engineer",
                                        "location": "Remote", "isRemote": True,
                                        "descriptionPlain": body, "compensation": comp}]})

        def _f(url, *a, **k):
            return (200, listing) if "api.ashbyhq.com" in url else (404, "")
        return with_fetch(_f, f"https://jobs.ashbyhq.com/{org}/{jid}")

    def _ac(ctype, interval, cur, lo, hi):
        return {"compensationType": ctype, "interval": interval, "currencyCode": cur,
                "minValue": lo, "maxValue": hi}
    RAMP = {"compensationTierSummary": "$211.4K – $290.6K • Offers Equity",
            "scrapeableCompensationSalarySummary": "$211.4K - $290.6K",
            "summaryComponents": [_ac("EquityPercentage", "NONE", None, None, None),
                                  _ac("Salary", "1 YEAR", "USD", 211400, 290600)]}
    r = _ashby_api("ashbyyear", RAMP)
    check(r.get("pay") == ["$211,400 - $290,600"],
          f"an Ashby API Salary component must reach pay: {r.get('pay')}")
    check("Offers Equity" in (r.get("comp_summary") or ""),
          f"the tier summary must be kept verbatim: {r.get('comp_summary')!r}")
    r = _ashby_api("ashbybody", RAMP, "Base salary $200,000 - $250,000.")
    check(r.get("pay") == ["$200,000 - $250,000"],
          f"a band printed in the Ashby body must still come first: {r.get('pay')}")
    HOURLY_C = {"compensationTierSummary": "$60.58 – $108.17 per hour • Offers Equity",
                "scrapeableCompensationSalarySummary": None,
                "summaryComponents": [_ac("EquityCashValue", "1 YEAR", "USD", None, None),
                                      _ac("Salary", "1 HOUR", "USD", 60.58, 108.17)]}
    r = _ashby_api("ashbyhour", HOURLY_C)
    check(r.get("pay") == ["$60.58 - $108.17 per hour"],
          f"an hourly Ashby component must be labelled per hour: {r.get('pay')}")

    # A sibling posting whose body LINKS the requested one must not be returned for it
    # (a posting resolved as the board's General Application): identity is the record's own id.
    _want = "7c1f4a2e-0b9d-4e55-9a3c-2f7d61e0aa01"
    _sib = json.dumps({"jobs": [
        {"id": "11111111-2222-4333-8444-555555555555", "title": "General Application",
         "location": "Remote", "descriptionPlain":
         f"See also https://jobs.ashbyhq.com/acme/{_want}"},
        {"id": _want, "title": "Example Engineer", "location": "Remote",
         "descriptionPlain": "Build benchmarks."}]})
    r = with_fetch(lambda url, *a, **k: (200, _sib) if "api.ashbyhq.com" in url else (404, ""),
                   f"https://jobs.ashbyhq.com/acme/{_want}")
    check(r.get("title") == "Example Engineer",
          f"an Ashby record that merely links the id must not be returned: {r.get('title')!r}")
    check(ashby_record_is({"jobUrl": f"https://jobs.ashbyhq.com/x/{_want.upper()}/"}, _want),
          "a record's own jobUrl names it, case and trailing slash aside")
    check(not ashby_record_is({"id": "other", "descriptionPlain": _want}, _want),
          "a description mention is not identity")
    # Components only, no text summary: the equity component is still basis evidence, and
    # must reach comp_summary as a word eval-prep's basis rule reads.
    r = _ashby_api("ashbyhourbare", {"summaryComponents": HOURLY_C["summaryComponents"]})
    check(r.get("pay") == ["$60.58 - $108.17 per hour"]
          and re.search(r"\bequity\b", r.get("comp_summary") or "", re.I),
          f"an equity component with no summary must still say equity: {r.get('comp_summary')!r}")
    for org, comp, why in (
            ("ashbycad", {"compensationTierSummary": "CA$138K – CA$189K",
                          "scrapeableCompensationSalarySummary": "CA$138K - CA$189K",
                          "summaryComponents": [_ac("Salary", "1 YEAR", "CAD", 138000, 189000)]},
             "a CAD Salary component"),
            ("ashbymonth", {"compensationTierSummary": "$12.5K per month",
                            "scrapeableCompensationSalarySummary": None,
                            "summaryComponents": [_ac("Salary", "1 MONTH", "USD", 12500, 12500)]},
             "a monthly Salary component"),
            ("ashbyequity", {"compensationTierSummary": "Offers Equity",
                             "summaryComponents": [_ac("EquityCashValue", "1 YEAR", "USD",
                                                       250000, 350000)]},
             "an equity-only component, which is not a salary band"),
            ("ashbynone", None, "no compensation object at all")):
        r = _ashby_api(org, comp)
        check(r.get("live") is True and r.get("pay") == [],
              f"{why} must not become a yearly USD band: {r.get('pay')}")
    # No structured Salary entry: the summary speaks, under the same rules. These are the
    # page path's only evidence, so they are pinned on the shared reader directly.
    for s, want, why in (("$197K - $246K", ["$197,000 - $246,000"], "a plain yearly summary"),
                         ("$211.4K - $290.6K", ["$211,400 - $290,600"], "a decimal-K summary"),
                         ("CA$138K - CA$189K", [], "a Canadian-dollar summary"),
                         ("US$200K - US$260K", ["$200,000 - $260,000"], "US$ is US dollars"),
                         ("AUS$150K - AUS$180K", [], "AUS$ is not US dollars"),
                         ("£80K - £100K", [], "a sterling summary"),
                         ("$12.5K per month", [], "a monthly summary"),
                         ("$35K per month", [], "a monthly summary PAY would otherwise read"),
                         ("$57 – $70 per hour", ["$57 - $70 per hour"], "an hourly summary"),
                         ("$60.5 – $70.5 per hour", ["$60.5 - $70.5 per hour"], "one-decimal hourly rates"),
                         ("$60K – $70K • This role will be paid hourly with a "
                          "minimum hourly expectation.", [], "hourly pay with no stated rate"),
                         ("", [], "an empty summary")):
        got = ashby_summary_pay(s)
        check(got == want, f"{why}: ashby_summary_pay({s!r}) gave {got}, want {want}")
    r = _ashby_api("ashbysummary", {"compensationTierSummary": "$197K – $246K",
                                    "scrapeableCompensationSalarySummary": "$197K - $246K",
                                    "summaryComponents": []})
    check(r.get("pay") == ["$197,000 - $246,000"],
          f"with no Salary component the summary must still be read: {r.get('pay')}")

    # ── The employer as the ATS record states it (issue #12) ─────────────────
    # eval-prep falls back to a slug only when no record names its employer, so each
    # adapter that CAN name one must keep doing so, and one that cannot must say None.
    _gh_named = json.dumps({"title": "Applied AI/ML Engineer",
                            "company_name": "Certum Legal Solutions",
                            "location": {"name": "United States (Remote)"},
                            "content": "&lt;p&gt;Remote, US.&lt;/p&gt;"})
    r = with_fetch(_fake_gh("certumlegalsolutions", body=_gh_named),
                   "https://job-boards.greenhouse.io/certumlegalsolutions/jobs/4165332906")
    check(r.get("company") == "Certum Legal Solutions",
          f"Greenhouse company_name must reach the result: {r.get('company')!r}")
    r = with_fetch(_fake_gh("acmeco", body=_GH_HIDDEN_LOC),
                   "https://job-boards.greenhouse.io/acmeco/jobs/1234567")
    check(r.get("live") is True and r.get("company") is None,
          f"a Greenhouse record naming no employer must say None: {r.get('company')!r}")
    got = ashby_from_page(_ASHBY_PAGE, "whatnot", "e8760e88-1ecc-0bb9-564e-a726f5e7f568")
    check((got or {}).get("company") == "Whatnot {HQ}",
          f"the Ashby page's organization.name must reach the result: {(got or {}).get('company')!r}")
    _sr_named = json.dumps({"name": "Senior Engineer", "company": {"identifier": "Experian",
                                                                   "name": "Experian"},
                            "location": {"city": "Costa Mesa", "region": "CA",
                                         "country": "us"}, "jobAd": {}})
    r = with_fetch(lambda *a, **k: (200, _sr_named),
                   "https://jobs.smartrecruiters.com/NBCUniversal3/794330812622252")
    check(r.get("ats") == "smartrecruiters" and r.get("company") == "Experian",
          f"SmartRecruiters company.name must reach the result: {r.get('company')!r}")
    check(stated_employer({"company": "a string, not a record"}, "company", "name") is None
          and stated_employer({"company_name": "  "}, "company_name") is None,
          "a malformed or blank employer field is None, never a crash or an empty name")
    r = with_fetch(lambda *a, **k: (200, _lever(YEAR)), LEVER_URL)
    check(r.get("company") is None,
          f"Lever's postings API names no employer, so the result must not invent one: "
          f"{r.get('company')!r}")

    # The shared helper itself, not only what the callers do with it.
    check(jload('{"a": 1}') == {"a": 1}, "jload must return a parsed object unchanged")
    check(jload("[1, 2]", want=list) == [1, 2], "jload must return a parsed array when asked")
    check(jload("[1, 2]") is UNREADABLE, "an array is not the object the caller wanted")
    check(jload("<html>") is UNREADABLE, "HTML is not JSON")
    check(jload("null") is UNREADABLE, "a bare null is not a posting record")
    check(jload("") is UNREADABLE, "an empty body is not a posting record")

    # ── BUG 8: a dict is not a POSTING, and {} both certified and closed reqs ──────
    # jload checked only the top-level type, so `{}` or {"error": "rate limited"} at
    # HTTP 200 reached every adapter. Lever/Greenhouse/Netflix/SmartRecruiters read that
    # as live=True; Workday (no canApply) and Workable (no state) read the SAME body as
    # live=False. One unread response, two opposite verdicts, neither of which had read
    # a posting.
    check(jload("{}", need=("title",)) is UNREADABLE,
          "an empty object is not a posting, whatever its type says")
    check(jload('{"error": "rate limited"}', need=("jobPostingInfo",)) is UNREADABLE,
          "a WAF error object is not a posting record")
    check(jload('{"jobPostingInfo": null}', need=("jobPostingInfo",)) is UNREADABLE,
          "a required field present as null is still absent")
    check(jload('{"title": "X", "state": "published"}', need=("title", "state"))
          == {"title": "X", "state": "published"},
          "a response carrying every required field must still be returned")
    # Posting dates: each ATS's shape normalises to one date, anything else to None.
    check(posted_iso("2026-10-15T05:28:20-04:00") == "2026-10-15", "Greenhouse first_published")
    check(posted_iso("2026-11-06") == "2026-11-06", "Workday startDate")
    check(posted_iso(1786469891368) == "2026-08-11", "Lever createdAt in epoch ms")
    check(posted_iso("Posted 6 Days Ago") is None and posted_iso(None) is None
          and posted_iso(True) is None, "a relative label or a non-date is not a posting date")
    check(greenhouse_record({"title": "X", "first_published": "2026-10-01T00:00:00Z"},
                            "b")["posted"] == "2026-10-01", "greenhouse_record carries posted")
    check(workday_record({"title": "X", "startDate": "2026-11-02"})["posted"] == "2026-11-02",
          "workday_record carries posted")
    # An empty search RAN. Requiring truthiness rather than presence would turn a clean
    # "found nothing" into "not checked" and stall workday_reslug for ever.
    check(jload('{"jobPostings": []}', need=("jobPostings",)) == {"jobPostings": []},
          "an empty list in a required field is a clean answer, not an unreadable one")
    # Netflix answers under `job`, under `data`, or at the top level: at least one of.
    check(jload('{"data": {"name": "X"}}', need=(("job", "data", "name"),))
          == {"data": {"name": "X"}}, "an alternatives tuple passes on any one member")
    check(jload('{"unrelated": 1}', need=(("job", "data", "name"),)) is UNREADABLE,
          "an alternatives tuple fails when none of its members is present")

    # ── BUG 8: a top-level name is not deep enough for a NESTED posting record ──
    # `{"jobPostingInfo": {}}` passed the top-level check and Workday then read
    # bool(canApply) off an empty object and reported the unread response as CLOSED.
    # A dotted path is the declaration, walked by _present(), rather than an
    # eleventh hand-written second look.
    check(jload('{"jobPostingInfo": {}}', need=("jobPostingInfo.canApply",)) is UNREADABLE,
          "an empty nested record must not satisfy a nested declaration")
    check(jload('{"jobPostingInfo": {"canApply": true}}',
                need=("jobPostingInfo.canApply",)) == {"jobPostingInfo": {"canApply": True}},
          "a nested field that is present must pass")
    # canApply FALSE is a posting that was read and cannot be applied to. Requiring
    # truthiness here would turn every genuinely closed req into "not checked" and
    # the pipeline would never retire one.
    check(jload('{"jobPostingInfo": {"canApply": false}}',
                need=("jobPostingInfo.canApply",)) is not UNREADABLE,
          "a nested false is a read answer, not an unreadable one")
    check(jload('{"jobPostingInfo": {"canApply": null}}',
                need=("jobPostingInfo.canApply",)) is UNREADABLE,
          "a nested null is still absent")
    check(jload('{"jobPostingInfo": "closed"}', need=("jobPostingInfo.canApply",))
          is UNREADABLE,
          "a scalar in the middle of a path cannot carry the field below it")
    check(jload('{"job": {"name": "X"}}', need=(("job.name", "data.name", "name"),))
          == {"job": {"name": "X"}},
          "an alternatives tuple of dotted paths passes on any one member")
    check(jload('{"job": {}}', need=(("job.name", "data.name", "name"),)) is UNREADABLE,
          "an alternatives tuple of dotted paths fails on an empty nested record")

    # Every adapter's own 200-with-{} verdict, because the loader being right is not the
    # same as the eleven call sites asking it the right question.
    EMPTY_200 = ("{}", 200)
    for label, url in [
        ("workday", "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
                    "/job/US-CA-Remote/X_JR2391853"),
        ("workable", "https://apply.workable.com/fixtureco/j/CD4903E67B"),
        ("lever", "https://jobs.lever.co/magnopus/3f63e800-a195-3071-ffbc-5586041c6472"),
        ("netflix", "https://explore.jobs.netflix.net/careers/job/712200781859-x"),
        ("smartrecruiters", "https://jobs.smartrecruiters.com/NBCUniversal3/794330812622252"),
        ("ashby", "https://jobs.ashbyhq.com/deepgram/0f1db59b-b272-644c-af35-f84c91963e3b"),
    ]:
        r = with_fetch(lambda *a, **k: (EMPTY_200[1], EMPTY_200[0]), url)
        check(r.get("live") is None,
              f"{label}: an empty object at HTTP 200 must be unknown, "
              f"got live={r.get('live')} ({r.get('note')})")

    # Netflix is the one adapter whose posting is NESTED, so its response can satisfy
    # `need` while the record inside it is empty. {"job": {}} passed the loader and
    # then returned live=True with a null title, which is the same unread-as-verdict
    # failure one level down.
    r = with_fetch(lambda *a, **k: (200, '{"job": {}}'),
                   "https://explore.jobs.netflix.net/careers/job/712200781859-x")
    check(r.get("live") is None,
          f"netflix: an empty posting record must be unknown, got live={r.get('live')}")
    # Workday's record is nested the same way, and this is the body that slipped past
    # the top-level check: not live, not closed, and it used to answer CLOSED.
    r = with_fetch(lambda *a, **k: (200, '{"jobPostingInfo": {}}'),
                   "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
                   "/job/US-CA-Remote/X_JR2391853")
    check(r.get("live") is None,
          f"workday: an empty nested posting record must be unknown, "
          f"got live={r.get('live')} ({r.get('note')})")
    # ...and the read answers still come through, so the nested declaration did not
    # turn every real closure into an unknown.
    for label, canapply, want in (("open", "true", True), ("closed", "false", False)):
        r = with_fetch(
            lambda *a, **k: (200, '{"jobPostingInfo": {"canApply": ' + canapply +
                             ', "title": "X", "location": "US, CA, Remote"}}'),
            "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
            "/job/US-CA-Remote/X_JR2391853")
        check(r.get("live") is want,
              f"workday: a read {label} posting must stay live={want}, "
              f"got {r.get('live')} ({r.get('note')})")
    # ── iCIMS, and the schema.org fallback behind it ─────────────────────────────
    # The last two rows in a 1264-row inbox that nothing could settle, 2026-09-21.
    IC = "https://careers-githubinc.icims.com/jobs/5640/login"
    # The line break after the location is deliberate: clean() renders it as a literal
    # backslash-n and the first version of the extractor swallowed the next heading whole,
    # returning "Remote, United States\\n Overview \\n GitHub is se".
    ICPAGE = ("<html><head><title>Staff Developer Advocate, GitHub Security Lab in Remote "
              "| Careers at US Remote</title></head><body>In this role you can work from "
              "Remote, United States\\nOverview\\nUSD $121,800.00 - USD $323,200.00"
              "</body></html>")
    seen = []

    def _icims(url, *a, **k):
        seen.append(url)
        return 200, ICPAGE

    r = with_fetch(_icims, IC)
    check(r.get("ats") == "icims" and r.get("live") is True
          and r.get("title") == "Staff Developer Advocate, GitHub Security Lab",
          f"icims must read the iframe view: {r.get('ats')} {r.get('live')} {r.get('title')}")
    # The iframe view is the whole trick: the human page is a single-page app that carries
    # no title at all, so the URL asked for has to be the `?in_iframe=1` one.
    check(seen and seen[0].endswith("/jobs/5640/job?in_iframe=1"),
          f"icims must request the server-rendered iframe view, asked for {seen[:1]}")
    check(r.get("location") == "Remote, United States",
          f"icims location must stop at the line break: {r.get('location')!r}")
    # A requisition that does not exist answers 410 there, which is the strongest closure
    # signal this file recognises.
    r = with_fetch(lambda *a, **k: (410, ""), IC)
    check(r.get("ats") == "icims" and r.get("live") is False,
          f"an icims 410 must close the row: {r.get('ats')} {r.get('live')}")
    # A tenant that serves its own not-found page with a 200 must not read as live.
    r = with_fetch(lambda *a, **k: (200, "<title>this job may be no longer available"
                                         "</title>"), IC)
    check(r.get("live") is not True,
          f"an icims not-found page at HTTP 200 must not be live: {r.get('live')}")

    # schema.org JobPosting. `validThrough` in the past is the employer's own statement,
    # which is real evidence where a 200 from a client-rendered shell is not.
    LD = ('<script type="application/ld&#x2B;json">{"@graph":[{"@type":"JobPosting",'
          '"title":"Applied Research Scientist","validThrough":"2026-06-29T20:08:18+00:00"}]}'
          '</script>')
    BI_URL = "https://builtin.com/job/applied-research-scientist-engineer/8534252"
    r = jsonld_expired(LD, BI_URL, today="2026-09-21")
    check(r and r.get("live") is False and r.get("title") == "Applied Research Scientist",
          f"an expired JobPosting must close the row: {r}")
    # The `+` in the MIME type is HTML-ESCAPED on the page that prompted this, so matching
    # the raw attribute finds nothing. That escape is the reason the first version missed it.
    check("ld&#x2B;json" in LD, "the fixture must keep the escaped MIME type")
    # Closing direction only. A future date, a missing one and an unparseable one all
    # decline, because a stale JobPosting left on a page is exactly the failure this file
    # keeps designing against and a generic page is the weakest place to take that risk.
    for body, why in ((LD.replace("2026-06-29", "2099-01-01"), "a future validThrough"),
                      ('<script type="application/ld+json">{"@type":"JobPosting",'
                       '"title":"x"}</script>', "no validThrough at all"),
                      ('<script type="application/ld+json">not json</script>',
                       "an unparseable block")):
        r = jsonld_expired(body, BI_URL, today="2026-09-21")
        check(r is None, f"{why} must settle nothing, got {r}")

    # ── The expired record has to BE the requested posting ──
    # A page embeds the job being viewed plus a "related roles" rail, each with its own
    # JobPosting. Closing on whichever expired one is found first retires a live row on a
    # stale neighbour, and inbox-liveness --mark consumes that verdict.
    def ld(*objs):
        return ('<script type="application/ld+json">'
                + json.dumps({"@graph": list(objs)}) + "</script>")

    REQUESTED = {"@type": "JobPosting", "title": "The Requested One",
                 "identifier": {"@type": "PropertyValue", "value": "8534252"},
                 "validThrough": "2099-01-01T00:00:00+00:00"}
    NEIGHBOUR = {"@type": "JobPosting", "title": "Somebody Else's Expired Job",
                 "identifier": {"@type": "PropertyValue", "value": "1982939"},
                 "validThrough": "2026-06-29T20:08:18+00:00"}

    # ── jsonld_describe: the page's record DESCRIBES the posting, never certifies it ──
    FULL = dict(REQUESTED, description="<p>Build agent eval harnesses.</p>",
                hiringOrganization={"@type": "Organization", "name": "Acme"},
                jobLocation=[{"@type": "Place", "address": {"addressLocality": "Denver",
                              "addressRegion": "CO", "addressCountry": "US"}}],
                jobLocationType="TELECOMMUTE",
                applicantLocationRequirements=[{"@type": "Country", "name": "United States"}],
                baseSalary={"@type": "MonetaryAmount", "currency": "USD",
                            "value": {"@type": "QuantitativeValue", "minValue": 210000,
                                      "maxValue": 260000, "unitText": "YEAR"}})
    _de = jsonld_describe(ld(dict(FULL, jobLocation=[{"@type": "Place", "address": {
        "addressLocality": "Los Angeles", "addressRegion": "CA", "addressCountry": "US"}}],
        applicantLocationRequirements=[{"@type": "Country", "name": "Germany"}])),
        "https://careers.acme.com/job/applied-research/8534252")
    check(_de and _de["location"] == "Germany - Remote",
          f"an office address must not stand in for a remote applicant restriction: {_de and _de['location']}")
    _parent = jsonld_describe(ld(dict(FULL, hiringOrganization={"name": "Globex Pictures"})),
                              "https://join.globexcareers.com/global/en/job/8534252")
    check(_parent and _parent["company"] is None,
          f"a stated employer the url's host does not name is not the company: {_parent}")
    d = jsonld_describe(ld(NEIGHBOUR, FULL), "https://careers.acme.com/job/applied-research/8534252")
    check(d and d["title"] == "The Requested One" and d["company"] == "Acme"
          and d["location"] == "United States - Remote"
          and d["pay"] == ["$210,000 - $260,000"] and "eval harnesses" in d["jd"]
          and "live" not in d,
          f"jsonld_describe must read the requested record whole and carry no liveness: {d}")
    check(jsonld_describe(ld(NEIGHBOUR), BI_URL) is None,
          "a page whose only record is ANOTHER posting describes nothing")
    _low = dict(FULL, description="<p>Pay: $186,500.00 - 252,300.00 USD Annual</p>",
                baseSalary={"value": {"minValue": 186500, "unitText": "YEAR"}})
    check((jsonld_describe(ld(_low), BI_URL) or {}).get("pay") == ["$186,500.00 - 252,300.00"],
          "a lone structured salary must yield to the body's full band")
    # A lone record that names ANOTHER url is a different posting, title match or not.
    check(jsonld_describe(ld(dict(FULL, identifier=None, title="AI Engineer",
                                  url="https://careers.example.com/jobs/222/ai-engineer")),
                          "https://careers.example.com/jobs/111/ai-engineer") is None,
          "a record stating a different url must not be read by its title")
    # Matched records that disagree on the PLACE describe nothing, in either order.
    # Onsite records: a remote applicant restriction would replace the office as the place.
    _la = dict(FULL, jobLocationType=None,
               jobLocation=[{"address": {"addressLocality": "Los Angeles", "addressRegion": "CA"}}])
    _be = dict(FULL, jobLocationType=None,
               jobLocation=[{"address": {"addressLocality": "Berlin", "addressCountry": "DE"}}])
    check(jsonld_describe(ld(_la, _be), BI_URL) is None and jsonld_describe(ld(_be, _la), BI_URL) is None,
          "matched records that disagree on location describe nothing")
    # baseSalary semantics: foreign currency, monthly units and single values.
    for _sal, _want in (({"currency": "EUR", "value": {"minValue": 200000, "maxValue": 250000, "unitText": "YEAR"}}, []),
                        ({"currency": "USD", "value": {"minValue": 30000, "maxValue": 40000, "unitText": "MONTH"}}, []),
                        ({"currency": "USD", "value": {"value": 210000, "unitText": "YEAR"}}, ["$210,000"]),
                        ({"currency": "USD", "value": {"minValue": 60, "maxValue": 80, "unitText": "HOUR"}},
                         ["$60.00 - $80.00 per hour"])):
        check(_ld_pay({"baseSalary": _sal}) == _want, f"_ld_pay({_sal}) = {_ld_pay({'baseSalary': _sal})}, want {_want}")
    _hr = jsonld_describe(ld(dict(FULL, description="<p>Build things.</p>",
                                  baseSalary={"currency": "USD", "value": {"minValue": 60, "maxValue": 80,
                                                                          "unitText": "HOUR"}})), BI_URL)
    check(_hr and (_hr.get("comp_summary") or "").startswith("Base salary:"),
          f"a structured salary must say it is BASE: {_hr and _hr.get('comp_summary')}")
    _MC = "https://careers.example.com/us/en/job/ACMEUSR100002EXT/Senior-Principal-AI-Engineer-Platform"
    _mc = dict(FULL, title="Senior Principal AI Engineer- Platform",
               identifier={"@type": "PropertyValue", "value": "R-100002"})
    check((jsonld_describe(ld(_mc), _MC) or {}).get("title") == _mc["title"],
          "a lone record whose title words are all in the url path describes it")
    check(jsonld_describe(ld(dict(_mc, title="Staff Data Engineer")), _MC) is None,
          "a lone record with a foreign identifier AND a title not in the path describes nothing")
    check(jsonld_expired(ld(dict(_mc, validThrough="2026-01-01")), _MC, today="2026-09-21") is None,
          "the title-in-path match must never reach the CLOSING reader")
    check(jsonld_describe(ld(dict(REQUESTED, identifier=None, title="A"),
                             dict(REQUESTED, identifier=None, title="B")), BI_URL) is None,
          "two anonymous records with different titles describe nothing")
    _ld_page = ld(FULL)
    with mock.patch.object(sys.modules[__name__], "fetch", lambda *a, **k: (200, _ld_page)):
        r = last_resort(BI_URL)
    check(r.get("ats") == "jsonld" and r.get("live") is None and r.get("title") == "The Requested One",
          f"last_resort must describe from the JobPosting and keep liveness unknown: {r}")
    r = jsonld_expired(ld(NEIGHBOUR, REQUESTED), BI_URL, today="2026-09-21")
    check(r is None,
          f"an expired NEIGHBOUR must not close the requested posting: {r}")
    # ...and the same page must still close when it is the requested record that expired.
    r = jsonld_expired(ld(dict(NEIGHBOUR, validThrough="2099-01-01T00:00:00+00:00"),
                          dict(REQUESTED, validThrough="2026-06-29T20:08:18+00:00")),
                       BI_URL, today="2026-09-21")
    check(r and r.get("title") == "The Requested One",
          f"the requested record expiring must still close: {r}")
    # A record naming a DIFFERENT url is excluded outright, even alone on the page.
    r = jsonld_expired(ld({"@type": "JobPosting", "title": "Elsewhere",
                           "url": "https://builtin.com/job/other-role/9253856",
                           "validThrough": "2026-06-29"}), BI_URL, today="2026-09-21")
    check(r is None, f"a record naming another url must not close this one: {r}")
    # ...while its own url, spelled with http and a trailing slash, still matches.
    r = jsonld_expired(ld({"@type": "JobPosting", "title": "Same Posting",
                           "url": "http://www.builtin.com/job/"
                                  "applied-research-scientist-engineer/8534252/",
                           "validThrough": "2026-06-29"}), BI_URL, today="2026-09-21")
    check(r and r.get("title") == "Same Posting",
          f"scheme, www and a trailing slash must not defeat the match: {r}")
    # Two anonymous records cannot be told apart, so the page settles nothing.
    ANON = {"@type": "JobPosting", "title": "Anonymous", "validThrough": "2026-06-29"}
    check(jsonld_expired(ld(ANON, dict(ANON, title="Another")), BI_URL,
                         today="2026-09-21") is None,
          "two records with no identity must be treated as ambiguous")
    # The bounded identifier match: 8534252 must not match inside 19083663.
    check(ld_identity({"identifier": {"value": "8534252"}},
                      "https://builtin.com/job/x/19083663") is not True,
          "an identifier must not match inside a longer number")
    # A non-empty identifier that does NOT appear is a different posting, not an unknown
    # one. Returning None let the single-posting rule treat the record as anonymous and
    # trust its expired date, so a page keeping one stale record for another job could
    # close this row on it.
    check(ld_identity({"identifier": {"value": "9253856"}}, BI_URL) is False,
          "a mismatched identifier must read as a DIFFERENT posting, not as unknown")
    check(ld_identity({"identifier": {"value": ""}}, BI_URL) is None,
          "an empty identifier carries nothing either way")
    r = jsonld_expired(ld({"@type": "JobPosting", "title": "Somebody Else",
                           "identifier": {"value": "9253856"},
                           "validThrough": "2026-06-29"}), BI_URL, today="2026-09-21")
    check(r is None,
          f"a lone record for another posting must not close this row: {r}")

    # ── Every adapter routes on the OUTER url ──────────────────────────────────
    # Found at one call site in inbox-liveness; auditing for the rest found
    # the same shape in twelve adapters here, which means a wrapper reached ANY caller of
    # the resolver rather than just that one. A posting url riding in a redirect or
    # tracking parameter belongs to another row, and resolving it returns ITS verdict for
    # this one.
    LEVER_UUID = "b7fa68ef-a543-549e-5c9b-dcaabf8a9b79"
    for wrapper in (f"https://t.example.com/c?to=https://jobs.lever.co/acme/{LEVER_UUID}",
                    f"https://t.example.com/r/https://jobs.lever.co/acme/{LEVER_UUID}",
                    "https://t.example.com/c?to=https://jobs.ashbyhq.com/acme/"
                    "0f1db59b-b272-644c-af35-f84c91963e3b",
                    "https://t.example.com/c?to=https://builtin.com/job/x/8534252"):
        r = with_fetch(lambda *a, **k: (200, "{}"), wrapper)
        check(r.get("ats") not in ("lever", "ashby", "successfactors"),
              f"an embedded posting must not claim the wrapper: {r.get('ats')} for "
              f"{wrapper[:58]}")
        # ...and the OUTER url's own status must not close the row either. Refusing the
        # wrapper and then probing it was the first fix, on the
        # reasoning that a status probe "can only ever close it", which is the bug stated
        # as the safeguard: a dead click-tracking endpoint answers 404 or 410 while the
        # posting it points at is untouched, and tracking links rot on their own schedule.
        # Both GONE statuses are asserted because last_resort closes on either.
        for gone in (404, 410):
            r = with_fetch(lambda *a, **k: (gone, ""), wrapper)
            check(r.get("live") is None,
                  f"a dead redirect must not close the posting it wrapped ({gone}): "
                  f"{r.get('live')} for {wrapper[:52]}")
    # A plain url with no wrapper still reaches last_resort and still CLOSES on a 410, so
    # the rule above narrowed nothing but the ambiguous case.
    r = with_fetch(lambda *a, **k: (410, ""), "https://careers.example.com/job/18463287")
    check(r.get("live") is False,
          f"an unwrapped url must still close on a 410: {r.get('live')}")

    # ── An empty board closes nothing ───────────────────────────────────────
    # `{"jobs": []}` parses and satisfies need=("jobs",), so the membership loop simply
    # found nothing and read that as absence. A WRONG org slug returns exactly this: the
    # bare `patronus` Ashby board is recorded in CLAUDE.md as a decoy serving an empty
    # array while the real board is `patronusaiinc`.
    ASHBY_URL = "https://jobs.ashbyhq.com/acme/0f1db59b-b272-644c-af35-f84c91963e3b"
    # A WAF page at HTTP 200 is not cached: the next row re-reads the board and gets the
    # real answer, instead of every row on that org inheriting "unreadable".
    _answers = iter([(200, "<html>challenge</html>"),
                     (200, json.dumps({"jobs": [{"id": "0f1db59b-b272-644c-af35-f84c91963e3b",
                                                 "title": "Engineer", "location": "Remote"}]}))])
    _flaky = lambda *a, **k: next(_answers)
    first = with_fetch(_flaky, ASHBY_URL)
    second = with_fetch(_flaky, ASHBY_URL)
    check(first.get("live") is None and second.get("live") is True,
          f"a bad board read must be retried, not cached: {first.get('live')} then "
          f"{second.get('live')} ({second.get('note')})")
    r = with_fetch(lambda *a, **k: (200, json.dumps({"jobs": []})), ASHBY_URL)
    check(r.get("live") is None,
          f"an EMPTY Ashby board must not close a row: {r.get('live')} {r.get('note')}")
    # Nor does a `jobs` value holding no posting record: a string, or a list of nulls.
    for junk in ("x", [None], [1, "a"]):
        r = with_fetch(lambda *a, j=junk, **k: (200, json.dumps({"jobs": j})), ASHBY_URL)
        check(r.get("live") is None,
              f"an Ashby board of non-records {junk!r} must not close a row: {r.get('live')}")
    # ...while a board that holds OTHER postings and not this one is a clean absence and
    # still closes, so the rule narrowed nothing but the unread case.
    r = with_fetch(lambda *a, **k: (200, json.dumps(
        {"jobs": [{"id": "0fe63b42-cbe0-cbe0-cbe0-13f944c76c5d", "title": "Other"}]})),
        ASHBY_URL)
    check(r.get("live") is False,
          f"a populated Ashby board without this posting still closes it: {r.get('live')}")

    # ── A locale where the Workday SITE belongs ───────────────────────────────
    # The old `(?:[\w-]{2,5}/)?` locale group is a LENGTH test, which CLAUDE.md already
    # records as wrong because Autodesk's real site is `Ext`. Read the other way it is
    # worse: the engine backtracks the optional group away, reads `en` as the site and
    # fabricates /wday/cxs/nvidia/en/job/..., an endpoint that never existed, whose 404
    # then closed the row. inbox-liveness.py refuses this url by shape and hands it here.
    r = with_fetch(lambda *a, **k: (404, ""),
                   "https://nvidia.wd5.myworkdayjobs.com/en/job/US-CA-Remote/X_JR2620896")
    check(r.get("live") is None,
          f"a locale-only Workday url must not be closed on a fabricated CXS path: "
          f"{r.get('live')} {r.get('note')}")
    # ...and a real site is still read, including one SHORTER than any locale code.
    _WD_OK = json.dumps({"jobPostingInfo": {"title": "Senior Engineer", "canApply": True,
                                            "location": "US, CA, Remote",
                                            "additionalLocations": []}})
    for site in ("NVIDIAExternalCareerSite", "Ext"):
        r = with_fetch(lambda *a, **k: (200, _WD_OK),
                       f"https://nvidia.wd5.myworkdayjobs.com/{site}/job/US-CA-Remote/"
                       f"X_JR2620896")
        check(r.get("ats") == "workday" and r.get("live") is True,
              f"the site {site!r} must still resolve: {r.get('ats')} {r.get('live')}")
    # ...and the locale rule is SHAPE, not length, in the direction that cost eight
    # Autodesk rows: a three-letter site is a site, a two-letter segment is a locale.
    check(WD_LOCALE_ONLY.match("en") and WD_LOCALE_ONLY.match("en-US")
          and not WD_LOCALE_ONLY.match("Ext"),
          "the Workday locale test must read shape, not length")
    # The url parse reads the optional locale by the same shape: a locale then a short site
    # keeps both, and a five-letter SITE is not swallowed as a locale.
    for _url, _site in (("https://autodesk.wd1.myworkdayjobs.com/en-US/Ext/job/X/Y_26WD161146", "Ext"),
                        ("https://acme.wd1.myworkdayjobs.com/Acmes/job/X/Y_R12345", "Acmes"),
                        ("https://acme.wd1.myworkdayjobs.com/Acmes/Careers/job/X/Y_R12345", None)):
        _m = WD_POSTING_URL.match(_url)
        check((_m.group(3) if _m else None) == _site,
              f"Workday url parse read site {(_m.group(3) if _m else None)!r} from {_url}, want {_site!r}")
    # Workday's myworkdaysite.com host is the same posting; it is rewritten to the
    # myworkdayjobs form, locale dropped, and every other url passes through untouched.
    check(canonical_workday_url("https://wd1.myworkdaysite.com/en-US/recruiting/acme/acmesite/job/"
                                "Los-Angeles-California/X_R1234567-1")
          == "https://acme.wd1.myworkdayjobs.com/acmesite/job/Los-Angeles-California/X_R1234567-1",
          "a myworkdaysite.com url must canonicalise to its myworkdayjobs.com form")
    check(canonical_workday_url("https://wd5.myworkdaysite.com/recruiting/acme/Ext/job/X/Y_R12345?src=li")
          == "https://acme.wd5.myworkdayjobs.com/Ext/job/X/Y_R12345",
          "a myworkdaysite.com url without a locale must canonicalise too")
    for _u in ("https://acme.wd1.myworkdayjobs.com/Acmes/job/X/Y_R12345",
               "https://tracker.example/r/wd1.myworkdaysite.com/recruiting/acme/S/job/X/Y_R1",
               "https://wd1.myworkdaysite.com/recruiting/acme/S/job/X/Y_R1?next=https%3A%2F%2Fjobs.lever.co%2Fz%2Fx"):
        check(canonical_workday_url(_u) == _u, f"canonical_workday_url must leave {_u} alone")
    check(canonical_workday_url("https://wd503.myworkdaysite.com/recruiting/osv_a10networks/A10/job/X/Y_R1")
          == "https://osv-a10networks.wd503.myworkdayjobs.com/A10/job/X/Y_R1",
          "an underscore tenant must be a hyphen in the canonical hostname")
    # The CXS path takes the tenant's real name, whose underscores the hostname writes as
    # hyphens; the host keeps its hyphens.
    check(cxs_base("osv-a10networks", "wd503", "A10CareerSite")
          == "https://osv-a10networks.wd503.myworkdayjobs.com/wday/cxs/osv_a10networks/A10CareerSite",
          "cxs_base must put the tenant's underscore form in the CXS path and keep the host")
    # A wrapper the DETECTOR cannot see, because the embedded address carries no scheme of
    # its own and wraps_another_url() counts schemes. Every
    # adapter is anchored at the outer host now, which is the rule inbox-liveness.py took
    # for its board routes earlier. The evidence that this reached here was a
    # case written in THAT file earlier, whose comment says in as many words that the
    # detector cannot see this shape and nothing but the anchor stands between the row and
    # the board: that file was anchored and the resolver it falls back to was not.
    for bare in (f"https://t.example.com/r/jobs.lever.co/acme/{LEVER_UUID}",
                 "https://t.example.com/r/jobs.ashbyhq.com/acme/"
                 "0f1db59b-b272-644c-af35-f84c91963e3b",
                 "https://t.example.com/r/agbo.breezy.hr/p/49a145320531",
                 "https://t.example.com/r/careers.example.icims.com/jobs/12345",
                 "https://t.example.com/r/apply.workable.com/acme/j/01AB66A4B7",
                 "https://t.example.com/r/jobs.apple.com/en-us/details/270740442",
                 "https://t.example.com/r/www.github.careers/careers-home/jobs/5742",
                 "https://t.example.com/r/jobs.smartrecruiters.com/acme/725755327755",
                 "https://t.example.com/r/job-boards.greenhouse.io/cresta/jobs/4233080640"):
        r = with_fetch(lambda *a, **k: (200, json.dumps({"jobs": [{"id": "other"}]})), bare)
        check(r.get("live") is not False,
              f"a scheme-less embedded posting must not close the wrapper row: "
              f"{r.get('ats')} {r.get('live')} for {bare[:56]}")
    # A scheme-less wrapper is also a WRAPPER, not merely a url the adapters decline.
    # Anchoring stops the embedded posting being RESOLVED and
    # does nothing about a branch that reads the OUTER url's status: the SuccessFactors
    # branch closes on `not (st == 200 and body)`, so a tracker answering 404 retired the
    # row with the body never consulted. Both GONE statuses, since that is what closes.
    for gone in (404, 410):
        r = with_fetch(lambda *a, **k: (gone, ""),
                       "https://tracker.example.com/r/foo.successfactors.com/job/x/123456")
        check(r.get("live") is None,
              f"a dead tracker must not close the posting it wrapped ({gone}): "
              f"{r.get('live')} {r.get('note')}")
    # ...while the SuccessFactors adapter keeps its power over a url that IS the posting,
    # including the Lionsgate shape whose host never says SuccessFactors. Removing that
    # is the cost this fix must not pay.
    r = with_fetch(lambda *a, **k: (410, ""),
                   "https://careers.lionsgate.com/job/Santa-Monica/123456")
    check(r.get("live") is False,
          f"an unwrapped SuccessFactors-shaped url must still close on a 410: "
          f"{r.get('live')}")
    # The detector's two halves, asserted directly, because the difference between them is
    # what makes it precise rather than merely strict. A vendor hostname inside a path is
    # a wrapper; the same vendor WORD as a folder on a company's own site is not.
    check(wraps_another_url("https://t.example.com/r/foo.successfactors.com/job/x/1") is True,
          "an embedded vendor hostname makes a url a wrapper")
    check(wraps_another_url("https://careers.acme.com/successfactors/job/x/123456") is False,
          "a vendor WORD as a path folder is not a wrapper; ATS_HOST is loose on purpose "
          "and must not be used against a path")
    check(wraps_another_url("https://jobs.ashbyhq.com/acme/075210ef360cf159e1af") is False,
          "a plain posting url is not a wrapper, and the outer host must not match itself")
    # ...including one stored WITHOUT a scheme, which this toolchain routes on purpose.
    # Cutting `^https?://[^/]*` leaves a bare url untouched, so it reads as wrapping
    # itself and every scheme-less row is refused. Found by an existing routing case in
    # inbox-liveness within a minute of the change, in the over-refusal direction that
    # loses rows quietly.
    check(wraps_another_url("job-boards.greenhouse.io/cresta/jobs/4233080640") is False,
          "a scheme-less posting url is not a url wrapping itself")
    # The trailing separator is what tells a redirect DESTINATION from a passing mention:
    # a path that merely ends in a vendor host names no posting there.
    check(wraps_another_url("https://careers.acme.com/integrations/greenhouse.io") is False,
          "a vendor host named at the END of a path is a mention, not a destination")
    # ...and the vendor half takes the same `/?#` separator set as the mapped half, since
    # a destination with no path still has a query and a fragment to carry an id in.
    for q in ("https://tracker.example.com/c?url=jobs.ashbyhq.com?jid=abc",
              "https://tracker.example.com/c?url=jobs.lever.co%3Fposting%3Dabc",
              "https://tracker.example.com/c?url=boards.greenhouse.io#4233080640"):
        check(wraps_another_url(q) is True,
              f"a path-less vendor destination is still a wrapper: {q[:64]}")
    # The encoded spelling, asserted here and not only in inbox-liveness, since this is
    # where the rule now lives and the caller reads it from here.
    check(wraps_another_url("https://t.example.com/c?to=https%3A%2F%2Fjobs.lever.co/"
                            "acme/075210ef360cf159e1af") is True,
          "a percent-encoded embedded url is still a wrapper")
    # A scheme-less destination in the QUERY, which is the commonest place a tracker puts
    # one and the place cutting the query first could never look.
    # Three spellings, because a rule that reads only the literal one is defeated by a
    # tracker that url-encodes its parameter, which they routinely do.
    for q in ("https://tracker.example.com/c?url=jobs.ashbyhq.com/acme/075210ef360cf159e1af",
              "https://tracker.example.com/c?url=jobs.ashbyhq.com%2Facme%b87e0f0332f7f25054",
              "https://tracker.example.com?url=jobs.ashbyhq.com/acme/075210ef360cf159e1af"):
        check(wraps_another_url(q) is True,
              f"a scheme-less destination in the query is still a wrapper: {q[:62]}")
    # ...and the whole point of it: the row is not closed on the tracker's own status.
    for gone in (404, 410):
        r = with_fetch(lambda *a, **k: (gone, ""),
                       "https://tracker.example.com/c?url=jobs.ashbyhq.com/acme/"
                       "075210ef360cf159e1af")
        check(r.get("live") is None,
              f"a dead tracker carrying its destination in the query must not close the "
              f"row ({gone}): {r.get('live')}")
    # The third spelling above is why the host is cut at `/`, `?` or `#` rather than at a
    # slash alone: with no path, the first slash sits INSIDE the embedded address, so
    # cutting there removes the very host being looked for.
    # And a real posting url with an ordinary query is still not a wrapper.
    check(wraps_another_url("https://boards.greenhouse.io/embed/job_app?for=cresta"
                            "&token=4233080640") is False,
          "a posting url whose own query carries its slug is not a wrapper")

    # ── A mapped COMPANY front end is a destination too ───────────────────────
    # A vendor list cannot be the whole rule: careers.adobe.com and careers.blizzard.com
    # are not ATS hostnames and this resolver maps both to Workday tenants through
    # portals.yml. portal_workday() keys on the PARSED host, so an embedded one matched
    # nothing, fell through to last_resort() and was closed on the tracker's own status.
    #
    # The mapping is STUBBED rather than read: portals.yml is User Layer, and a case that
    # depends on Adobe still being in it tests the file's contents instead of this rule.
    _real_pw = sys.modules[__name__].portal_workday
    try:
        sys.modules[__name__].portal_workday = (
            lambda u: ("Acme", "acme", "wd5", "Ext") if "careers.acme.com" in u else None)
        check(wraps_another_url("https://tracker.example.com/c?url=careers.acme.com/"
                                "us/en/job/R134330/x") is True,
              "a mapped company front end inside a wrapper is still a wrapper")
        # ...in the path as well as the query, and percent-encoded.
        check(wraps_another_url("https://tracker.example.com/r/careers.acme.com/"
                                "us/en/job/R134330/x") is True,
              "a mapped front end embedded in the PATH is a wrapper too")
        check(wraps_another_url("https://tracker.example.com/c?url=careers.acme.com"
                                "%2Fus%2Fen%2Fjob%2FR134330") is True,
              "an encoded mapped front end is a wrapper too")
        # ...while the same host as the OUTER url is simply this row's own posting, which
        # is the direction that must not be lost: those rows are the reason the front-end
        # mapping exists at all.
        check(wraps_another_url("https://careers.acme.com/us/en/job/R134330/x") is False,
              "the mapped front end as the outer host is this row's own posting")
        # A host-shaped segment portals.yml does NOT map is not a wrapper either, so the
        # rule stays a question about this resolver's own mappings rather than a guess
        # about anything that looks like a hostname.
        check(wraps_another_url("https://careers.example.com/r/unknown.vendor.xyz/"
                                "job/1") is False,
              "a host-shaped segment nothing maps is not a wrapper")
        # And the same separator rule as the vendor half, for the same reason: a host
        # named at the END of a path points at no posting, so it is a mention rather than
        # a destination. Stated as a case because the two halves have to agree, and
        # because without one the trailing `/` in EMBEDDED_HOST is a mutation that
        # cannot fail.
        check(wraps_another_url("https://careers.example.com/partners/"
                                "careers.acme.com") is False,
              "a mapped front end named at the end of a path is a mention, not a "
              "destination")
        # ...but a destination with NO PATH is still a destination, because a requisition
        # fits in a query or a fragment. The separator set here has
        # to be the same `/?#` the outer host cut already uses; it was `/` alone, applied
        # one place and not the other.
        for q in ("https://tracker.example.com/c?url=careers.acme.com?job=R185011",
                  "https://tracker.example.com/c?url=careers.acme.com%3Fjob%3DR123456",
                  "https://tracker.example.com/c?url=careers.acme.com#R185011",
                  "https://tracker.example.com/c?url=careers.acme.com%23R185011"):
            check(wraps_another_url(q) is True,
                  f"a path-less mapped destination is still a wrapper: {q[:64]}")
        for gone in (404, 410):
            r = with_fetch(lambda *a, **k: (gone, ""),
                           "https://tracker.example.com/c?url=careers.acme.com"
                           "%3Fjob%3DR123456")
            check(r.get("live") is None,
                  f"a dead tracker carrying a path-less destination must not close the "
                  f"row ({gone}): {r.get('live')}")
        for gone in (404, 410):
            r = with_fetch(lambda *a, **k: (gone, ""),
                           "https://tracker.example.com/c?url=careers.acme.com/us/en/"
                           "job/R134330/x")
            check(r.get("live") is None,
                  f"a dead tracker carrying a mapped front end must not close the row "
                  f"({gone}): {r.get('live')}")
    finally:
        sys.modules[__name__].portal_workday = _real_pw
    # ...and every one of those hosts still resolves as the OUTER url, so the anchor cost
    # no coverage. Asserted per host rather than once, because an anchor written slightly
    # wrong for one provider is a silent loss of that provider's rows.
    for plain, want in ((f"https://jobs.lever.co/acme/{LEVER_UUID}", "lever"),
                        ("https://jobs.ashbyhq.com/acme/"
                         "0f1db59b-b272-644c-af35-f84c91963e3b", "ashby"),
                        ("https://agbo.breezy.hr/p/49a145320531", "breezy"),
                        ("https://www.github.careers/careers-home/jobs/5742", "github"),
                        ("https://apply.workable.com/acme/j/01AB66A4B7", "workable")):
        r = with_fetch(lambda *a, **k: (0, ""), plain)
        check(r.get("ats") == want,
              f"the anchor must not cost {want} its own rows: got {r.get('ats')}")
    # ...and the same posting as the OUTER url still routes, tracking tag and all.
    r = with_fetch(lambda *a, **k: (0, ""),
                   f"https://jobs.lever.co/acme/{LEVER_UUID}?utm_source=linkedin")
    check(r.get("ats") == "lever",
          f"a tracking tag must not stop the real adapter: {r.get('ats')}")
    # The exemption list, asserted in the SOURCE so it cannot quietly grow. Only the
    # Greenhouse gh_jid and Eightfold's `?domain=` may read the query, because those are
    # the two places a posting identity legitimately lives there.
    with open(os.path.abspath(__file__), encoding="utf-8") as _fh2:
        _rsrc = _fh2.read()
    _rbody = _rsrc.split("\ndef resolve(url):", 1)[1].split("\nROUTE_CASES", 1)[0]
    _whole = [x for x in re.findall(r"re\.search\(r?\"[^\"]*\", u[,)]", _rbody)
              if "gh_jid" not in x and "domain=" not in x]
    check(not _whole,
          f"every adapter in resolve() must route on `ou`, not the whole url. The only "
          f"exemptions are the Greenhouse gh_jid and Eightfold's ?domain=, because those "
          f"are the two places a posting identity legitimately lives in a query: {_whole}")
    # And routing on `ou` is only half of it, because `ou` still holds the whole PATH: an
    # adapter searching it unanchored finds its host anywhere along the string, which is
    # how a scheme-less wrapper reached the Ashby adapter. Every
    # pattern naming an ATS host must begin at the outer host. Asserted over the SOURCE
    # rather than through behaviour, because the next adapter has no case here yet and
    # "someone will remember" is what failed in this file three rounds running.
    #
    # Scoped to the patterns matched against `ou`, which is exactly the set that routes a
    # ROW's url. The same host names appear in patterns read against page HTML ("does this
    # page mention another ATS") and against portals.yml entries, and those are matching a
    # document or a config value rather than deciding whose posting this row is, so they
    # are neither anchored nor should be. The first draft of this check scanned the whole
    # file and flagged all six of them.
    # STATED AS AN EXEMPTION LIST, not as a list of known hosts. Keying on the ATS names
    # already in the file makes the check blind to the case it exists for: a NEW adapter
    # for a vendor nobody has heard of yet is exactly what will be added unanchored, and a
    # host list cannot name it in advance. That was not hypothetical, it was the first
    # draft, and a mutation adding an unanchored `newats\.com` route stayed green.
    #
    # So every pattern matched against `ou` must be anchored, and the two that are
    # legitimately not are named here. Opting out is then a visible edit to this tuple
    # rather than the silent default, which is the same shape as the query-exemption list
    # directly above.
    _EXEMPT_UNANCHORED = (
        # A keyword test rather than a host match: does this url mention SuccessFactors at
        # all. Lionsgate IS SuccessFactors and its url never says so, so this branch has
        # to be able to claim a url on shape alone, which is why anchoring it is not the
        # answer here the way it was for the nine host-shaped adapters.
        #
        # THE JUSTIFICATION WRITTEN HERE EARLIER WAS WRONG, and review quoted it back.
        # It said the branch "reads the OUTER url's body and declines
        # unless that body mentions SuccessFactors too, so it cannot answer for an
        # embedded one". That is true of the LIVE path and false of the closing one:
        # `if sf_named or not (st == 200 and body)` returns unresolved(st), so a wrapper
        # whose tracker answered 404 was closed without the body ever being consulted.
        # What actually protects it is wraps_another_url(), which now also sees an
        # embedded ATS host that dropped its scheme, so a url like
        # `https://tracker.example/r/foo.successfactors.com/job/x/123456` never reaches
        # any adapter. The lesson is narrower than the bug: an exemption is only as good
        # as the reason written next to it, and a reason that covers one path through a
        # branch is not a reason.
        'r"successfactors"',
        # The same shape test, anchored at the END rather than at the host, and covered by
        # the same refusal.
        r'r"/job/[^/]+/\d{6,}/?$"',
    )
    # The capture is the PATTERN LITERAL and nothing else: an optional `OUTER_HOST +`
    # followed by one or more adjacent string literals, which is how the multi-line
    # Greenhouse pattern is written. A plain `(.*?)` with re.S looked equivalent and is
    # not, because it spans from one adapter's `re.search(` to a LATER `, ou`, swallowing
    # the code between them and reporting an innocent `\bremote\b` test as an unanchored
    # Lever route. It flagged exactly that on the first run.
    _routing = re.findall(r're\.search\(\s*((?:OUTER_HOST \+ )?r?"[^"]*"'
                          r'(?:\s*r?"[^"]*")*)\s*,\s*ou\s*[,)]', _rbody, re.S)
    # A SCANNER THAT MATCHES NOTHING PASSES EVERYTHING. If the capture above is ever
    # broken by a reformat, the list comprehension below runs over an empty list and the
    # check reports success for a file it never read, which is the vacuous-guard shape
    # this repo keeps finding. So the scan asserts it FOUND the adapters before judging
    # them. Nine host-shaped routes exist today; the floor is deliberately below that so
    # removing one provider is not a test failure, and far enough above zero to catch a
    # capture that has stopped working.
    check(len(_routing) >= 8,
          f"the adapter scan matched only {len(_routing)} routing pattern(s), so it is "
          f"not reading resolve() any more and the anchor check below proves nothing")
    _unanchored = [" ".join(x.split())[:72] for x in _routing
                   if "OUTER_HOST" not in x and not x.strip().startswith('r"^')
                   and " ".join(x.split()) not in _EXEMPT_UNANCHORED]
    check(not _unanchored,
          f"every adapter pattern matched against `ou` must be anchored at the outer "
          f"host, with OUTER_HOST or an explicit ^, or a wrapper carrying that host in "
          f"its path resolves the embedded posting and returns ITS verdict for this row. "
          f"If a pattern genuinely is not a host match, name it in _EXEMPT_UNANCHORED "
          f"with the reason: {_unanchored}")
    # SR_URL is compiled above resolve() rather than inline, so the scan over the function
    # body cannot see it, and it is a row-routing pattern like any other.
    check(all(p.pattern.startswith(OUTER_HOST) for p in SR_URL),
          "both SmartRecruiters patterns must be anchored at the outer host")

    # ── Workday front ends: the id comes from the PATH, and matches on CANONICAL
    # ── ids rather than substrings ─────────────────────────────────────────────
    BLZ_FRONT = "https://careers.blizzard.com/global/en/job/R095439/senior-manager"

    # The CXS search is a POST and the detail is a GET, so BOTH have to be stubbed. The
    # first version of these cases patched only fetch(), which left the search hitting the
    # real Blizzard tenant: they failed for a reason that had nothing to do with the code
    # under test and would have passed or failed on whatever that board holds today.
    WD_DETAIL = json.dumps({"jobPostingInfo": {
        "title": "Senior Manager", "canApply": True, "location": "Irvine, CA",
        "additionalLocations": [], "jobDescription": "<p>Cinematics.</p>"}})

    def with_wd_front(postings, url):
        """A portals.yml Workday front end whose tenant search returns exactly these."""
        with mock.patch.object(sys.modules[__name__], "post",
                               lambda *a, **k: (200, json.dumps({"jobPostings": postings}))), \
             mock.patch.object(sys.modules[__name__], "fetch",
                               lambda *a, **k: (200, WD_DETAIL)):
            return resolve(url)

    # A NEAR match must not answer for the requested req. R095439 against R0334632.
    r = with_wd_front([{"externalPath": "/job/Irvine/Other-Role_R0334632"}], BLZ_FRONT)
    check(r.get("live") is False,
          f"a longer requisition must not satisfy a shorter one: {r.get('live')} "
          f"{r.get('note')}")
    # ...while the SAME req spelled with a separator must still match.
    r = with_wd_front([{"externalPath": "/job/Irvine/Senior-Manager_R-095439"}], BLZ_FRONT)
    check(r.get("ats") == "workday" and r.get("live") is True,
          f"R-095439 and R095439 are one requisition: {r.get('ats')} {r.get('live')}")
    # A tracking parameter alongside a real path req: the PATH must win.
    r = with_wd_front([{"externalPath": "/job/Irvine/Senior-Manager_R095439"}],
                      BLZ_FRONT + "?utm_campaign=JR48085")
    check(r.get("live") is True,
          f"a path requisition must outrank a tracking parameter: {r.get('live')}")
    # And the case that actually reproduces the bug: a mapped front end with NO req in its
    # path, only a req-shaped marketing tag. Unstripped, JR48085 is read as the req, misses
    # on the Blizzard tenant, and workday_by_req closes the row on the strength of it.
    # The first version of this case put a req in the path too, so stripping changed
    # nothing and the mutation stayed green: it asserted the right words about the wrong
    # URL.
    r = with_wd_front([{"externalPath": "/job/Irvine/Senior-Manager_R095439"}],
                      "https://careers.blizzard.com/global/en/search?utm_campaign=JR48085")
    check(r.get("live") is not False,
          f"a req-shaped tracking tag with no path requisition must not close a row: "
          f"{r.get('live')} {r.get('note')}")
    check(canon_req("R-095439") == canon_req("r_095439") == "R095439",
          "canon_req must fold separators and case")

    # ── A full page is not an absence ──────────────────────────────────────────
    # `searchText` is fuzzy, so the exact requisition can rank below twenty partial
    # matches. Reading one page and closing on the id not being in it retires a live row,
    # and inbox-liveness --mark acts on exactly that verdict.
    HIT = {"externalPath": "/job/Irvine/Senior-Manager_R095439"}

    def wd_filler(n, tag="a"):
        """n postings that are not the requested req, with ids that cannot collide."""
        return [{"externalPath": f"/job/Irvine/Filler-{tag}{i}_R09{i:04d}"} for i in range(n)]

    def wd_paged(pages, url=BLZ_FRONT):
        """A tenant serving one (postings, total) per offset. `total` None omits the key."""
        def served(_u, payload):
            page = payload["offset"] // WD_SEARCH_LIMIT
            postings, total = pages[page] if page < len(pages) else ([], None)
            body = {"jobPostings": postings}
            if total is not None:
                body["total"] = total
            return (200, json.dumps(body))
        with mock.patch.object(sys.modules[__name__], "post", served), \
             mock.patch.object(sys.modules[__name__], "fetch",
                               lambda *a, **k: (200, WD_DETAIL)):
            return resolve(url)

    r = wd_paged([(wd_filler(20), 100), (wd_filler(20, "b"), 100),
                  (wd_filler(19, "c") + [HIT], 100)])
    check(r.get("ats") == "workday" and r.get("live") is True,
          f"a requisition ranked onto page 3 must still be found: {r.get('live')} "
          f"{r.get('note')}")
    # The CrowdStrike trap from CLAUDE.md, one layer down: `total` is trustworthy on the
    # FIRST page only. Re-reading it per page lets a later 0 declare the walk finished.
    r = wd_paged([(wd_filler(20), 100), (wd_filler(20, "b"), 0),
                  (wd_filler(19, "c") + [HIT], 0)])
    check(r.get("live") is True,
          f"a later page's total must not end the walk: {r.get('live')} {r.get('note')}")
    # Results still outstanding when the bound is reached: unknown, never closed.
    r = wd_paged([(wd_filler(20, chr(97 + i)), 200) for i in range(WD_SEARCH_PAGES)])
    check(r.get("live") is not False,
          f"a truncated walk must not close a row: {r.get('live')} {r.get('note')}")
    # Served fewer than it claimed, then stopped. One response disagreeing with itself is
    # not an absence, and jload()'s rule says an unread answer settles nothing.
    r = wd_paged([(wd_filler(5), 50)])
    check(r.get("live") is not False,
          f"a board serving less than its own total must not close a row: "
          f"{r.get('live')} {r.get('note')}")
    # ...and the closing direction still works once the result set genuinely ENDS.
    r = wd_paged([(wd_filler(20), 25), (wd_filler(5, "b"), 25)])
    check(r.get("live") is False and "complete search" in (r.get("note") or ""),
          f"a req absent from a fully read result set is closed: {r.get('live')} "
          f"{r.get('note')}")

    # ── Identity in the QUERY string ─────────────────────────────────────────
    # A page whose postings differ only by query parameter: discarding the query makes
    # every one of them compare equal, so an expired neighbour closes the live row.
    LIVE_Q = "https://jobs.example.com/apply?id=live"
    check(_same_posting(LIVE_Q, "https://jobs.example.com/apply?id=dead") is False,
          "two postings differing only by query id are not the same posting")
    check(_same_posting(LIVE_Q, LIVE_Q) is True, "a url must match itself")
    r = jsonld_expired(ld({"@type": "JobPosting", "title": "The Dead Neighbour",
                           "url": "https://jobs.example.com/apply?id=dead",
                           "validThrough": "2026-06-29"},
                          {"@type": "JobPosting", "title": "The Live One",
                           "url": LIVE_Q, "validThrough": "2099-01-01"}),
                       LIVE_Q, today="2026-09-21")
    check(r is None,
          f"an expired neighbour identified by query must not close this row: {r}")
    # ...while tracking parameters, which describe the visit and not the posting, must not
    # defeat a match that is otherwise identical.
    check(_same_posting("https://jobs.example.com/apply?id=live&utm_source=linkedin"
                        "&lang=en", LIVE_Q) is True,
          "tracking parameters must not break an otherwise identical match")
    # ── Contradictory expiry records ─────────────────────────────────────────
    # Two records that BOTH pass the identity test above and disagree: a CMS leaving a
    # stale copy beside the live one, or an aggregator embedding its own cache. Closing on
    # whichever came first in the DOM makes liveness depend on markup order, and it fails
    # in the direction that retires a live row. Asserted in BOTH orders, because a rule
    # that reads the first record is right half the time by accident.
    CONTRA = "https://jobs.example.com/apply?id=live"
    for first, second in (("2026-06-29", "2099-01-01"), ("2099-01-01", "2026-06-29")):
        r = jsonld_expired(ld({"@type": "JobPosting", "url": CONTRA,
                               "validThrough": first},
                              {"@type": "JobPosting", "url": CONTRA,
                               "validThrough": second}),
                           CONTRA, today="2026-09-21")
        check(r is None,
              f"contradictory expiry records must settle nothing ({first} then "
              f"{second}): {r}")
    # ...while records that AGREE the posting expired still close it.
    r = jsonld_expired(ld({"@type": "JobPosting", "url": CONTRA,
                           "validThrough": "2026-06-29"},
                          {"@type": "JobPosting", "url": CONTRA,
                           "validThrough": "2026-07-01"}),
                       CONTRA, today="2026-09-21")
    check(r is not None and r.get("live") is False,
          f"two records agreeing the posting expired must still close it: {r}")

    # An UNRECOGNISED parameter is kept, so the list failing behind declines a match rather
    # than inventing one. That is the only direction this is allowed to be wrong in.
    check(_same_posting("https://jobs.example.com/apply?id=live&somethingnew=1",
                        LIVE_Q) is False,
          "an unrecognised parameter must make the comparison stricter, not looser")
    # A hostname is case-insensitive; a PATH is not. `/jobs/ABC` and `/jobs/abc` are two
    # resources, and folding them let an expired neighbour close the requested row.
    check(_same_posting("https://jobs.example.com/jobs/ABC",
                        "https://jobs.example.com/jobs/abc") is False,
          "two paths differing only in case are two postings")
    check(_same_posting("https://JOBS.Example.COM/jobs/ABC",
                        "https://jobs.example.com/jobs/ABC") is True,
          "the HOST is case-insensitive even though the path is not")
    # On a hash-routed careers site the FRAGMENT is the posting identity.
    check(_same_posting("https://careers.example.com/#/jobs/live",
                        "https://careers.example.com/#/jobs/dead") is False,
          "two postings differing only by fragment are two postings")
    check(_same_posting("https://careers.example.com/#/jobs/live",
                        "https://careers.example.com/#/jobs/live") is True,
          "the same hash route must still match itself")
    # ...and an expired record for the dead route must not close the live one.
    HASH_LIVE = "https://careers.example.com/#/jobs/live"
    r = jsonld_expired(ld({"@type": "JobPosting", "title": "The Dead Route",
                           "url": "https://careers.example.com/#/jobs/dead",
                           "validThrough": "2026-06-29"}), HASH_LIVE, today="2026-09-21")
    check(r is None, f"an expired hash route must not close a different one: {r}")

    # End to end through resolve(), which is where the SuccessFactors shape rule used to
    # swallow this URL. builtin.com matches `/job/<slug>/<digits>`, and an adapter that
    # claims a URL it cannot read denies every later reader its turn.
    r = with_fetch(lambda *a, **k: (200, LD),
                   "https://builtin.com/job/applied-research-scientist-engineer/8534252")
    check(r.get("ats") == "jsonld" and r.get("live") is False,
          f"a shape-only SuccessFactors match must fall through to the page's own "
          f"JobPosting: {r.get('ats')} {r.get('live')} {r.get('note')}")

    # The 405 retry, asserted at the TRANSPORT layer, because every other case here mocks
    # fetch() itself and so could never see it. A 405 describes the request: iCIMS answers
    # one to the spoofed Chrome User-Agent this file sends and 200 to a plain client.
    _calls = []

    class _Resp:
        status = 200

        def read(self):
            return b"<title>ok</title>"

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

    def _urlopen(req, *a, **k):
        _calls.append(dict(req.headers))
        if len(_calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 405, "Not Allowed", {}, None)
        return _Resp()

    with mock.patch.object(urllib.request, "urlopen", _urlopen):
        st, body = fetch("https://x/y", accept=HTML_ACCEPT)
    check(st == 200 and "ok" in (body or ""),
          f"a 405 must be retried as a plain client, got {st}")
    check(len(_calls) == 2 and not _calls[1],
          f"the retry must send no custom headers at all: {_calls}")

    # The same retry on the CURL path, which is the one that runs when urllib fails at the
    # TLS layer. That is exactly the environment the fallback exists for, so a 405 there
    # left the host unresolvable on the machines that need it most.
    class _Proc:
        def __init__(self, text):
            self.stdout = text

    _cmds = []

    def _run(cmd, *a, **k):
        _cmds.append(cmd)
        return _Proc("<title>ok</title>\n405" if len(_cmds) == 1
                     else "<title>ok</title>\n200")

    with mock.patch.object(urllib.request, "urlopen",
                           lambda *a, **k: (_ for _ in ()).throw(OSError("tls"))), \
            mock.patch.object(subprocess, "run", _run):
        st, body = fetch("https://x/y", accept=HTML_ACCEPT)
    check(st == 200 and "ok" in (body or ""),
          f"curl must retry a 405 as a plain client, got {st}")
    check(len(_cmds) == 2 and "-H" in _cmds[0] and "-H" not in _cmds[1],
          f"the curl retry must drop every -H: {[c.count('-H') for c in _cmds]}")

    # Greenhouse reads the opposite way round from Workday on the same body, which is
    # what made one unread response both certify and close postings.
    r = with_fetch(lambda *a, **k: (200, "{}"),
                   "https://job-boards.greenhouse.io/cresta/jobs/5055750430")
    check(r.get("live") is None,
          f"greenhouse: an empty object at HTTP 200 must be unknown, "
          f"got live={r.get('live')} ({r.get('note')})")

    # The mechanism, asserted in the SOURCE, so a twelfth adapter added next year cannot
    # quietly skip it. Every adapter call that parses a response body must declare the
    # posting shape it needs; the Breezy board is the one exemption, because an array has no
    # fields and its own "parsed but held no posting" check sits directly below it.
    with open(os.path.abspath(__file__), encoding="utf-8") as _fh:
        _src = _fh.read()
    _calls = re.findall(r"jload\((body\w*)([^)]*)\)", _src)
    _bare = [a + b for a, b in _calls if "need=" not in b and "want=list" not in b]
    check(not _bare,
          f"every jload() of a response body must declare need=; bare calls: {_bare}")
    check(len(_calls) >= 11,
          f"the jload call-site scan found only {len(_calls)} calls; the scan is broken")

    # The ORDER of the two greenhouse_claim() passes, asserted in the source for the same
    # reason. It is the property that demoted the host blacklist from the guarantee to an
    # optimisation, and no single resolve() result can observe it: today every adapter
    # whose URLs carry a long numeric id is ALSO named in that blacklist, so moving the
    # guess back to the front breaks nothing that the suite can currently see. That is
    # precisely the reading under which the arrangement quietly reverts, and the twelfth
    # adapter added next year is the one that would pay for it.
    _body = _src.split("\ndef resolve(url):", 1)[1].split("\nROUTE_CASES", 1)[0]
    # find(), not index(): a missing call site must FAIL this check with its message
    # rather than raise out of the suite, since the message is the whole point.
    _declared, _guess = (_body.find("allow_inference=False"), _body.find("allow_inference=True"))
    check(0 <= _declared < _body.find("jobs\\.ashbyhq\\.com"),
          f"the DECLARED-Greenhouse pass must run before the first adapter (at {_declared})")
    check(_guess > _body.find("portal_workday(u)") >= 0,
          "the INFERRED Greenhouse guess must run after every adapter and after the "
          "portals.yml Workday lookup: an inference must never pre-empt a lookup that "
          "could have answered authoritatively")
    check(_body.count("greenhouse_claim(") == 2,
          f"resolve() must call greenhouse_claim exactly twice, once per confidence "
          f"level; found {_body.count('greenhouse_claim(')}")

    # ── BUG 6: workday_reslug could not say whether it had actually read the board ──
    # It returned a bare None both when the tenant search ran cleanly and the req was
    # genuinely absent, and when the search never ran. The caller read every None as
    # "absent from tenant search = closed", so a transient CXS failure retired a live job.
    WD = ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
          "/job/US-CA-Remote/X_JR2391853")
    HIT = json.dumps({"jobPostings": [
        {"externalPath": "/job/US-CA-Remote/Senior-Engineer_JR2391853"}]})
    LIVE = json.dumps({"jobPostingInfo": {"title": "Senior Engineer", "canApply": True,
                                          "location": "US, CA, Remote",
                                          "additionalLocations": [],
                                          "jobDescription": "<p>Agents.</p>"}})

    def with_wd(post_result, detail=(403, ""), live_body=LIVE):
        """403 on the saved path, then whatever the tenant search is made to answer."""
        def _fetch(url, *a, **k):
            return ((200, live_body) if "JR2391853" in url and "Senior-Engineer" in url
                    else detail)
        with mock.patch.object(sys.modules[__name__], "fetch", _fetch), \
             mock.patch.object(sys.modules[__name__], "post",
                               lambda *a, **k: post_result):
            return resolve(WD)

    # The search ran and answered cleanly with nothing. That is real evidence of absence.
    r = with_wd((200, json.dumps({"jobPostings": []})))
    check(r.get("live") is False and "= closed" in (r.get("note") or ""),
          f"a clean search finding nothing is a closure: {r.get('live')} / {r.get('note')}")
    # The search did not run. Same empty hand, no evidence in it.
    for label, res in (("transport failure", (0, "")),
                       ("tenant refused the query", (422, "")),
                       ("server error", (500, "")),
                       ("200 but unparseable JSON", (200, "<html>WAF interstitial</html>"))):
        r = with_wd(res)
        check(r.get("live") is None and "unknown" in (r.get("note") or ""),
              f"{label}: nothing was read, so liveness is unknown, not closed "
              f"(got live={r.get('live')} / {r.get('note')})")
    # ...and the happy path still resolves, so the 2-tuple did not break the rescue.
    r = with_wd((200, HIT))
    check(r.get("live") is True and r.get("reslugged") is True,
          f"a stale slug must still be rescued by the search: {r.get('note')}")
    # The re-slugged branch issues the same bool(canApply) verdict off the same nested
    # record, so it needs the same nested declaration. A search that found the current
    # path and then read an empty record has checked nothing.
    r = with_wd((200, HIT), live_body='{"jobPostingInfo": {}}')
    check(r.get("live") is None,
          f"a re-slugged empty nested record must be unknown, got live={r.get('live')} "
          f"({r.get('note')})")
    # The search found the current path and its detail read came back empty: nothing was
    # read, so that is unknown. It used to fall through to "absent from search = closed".
    r = with_wd((200, HIT), live_body="")
    check(r.get("live") is None,
          f"a failed read of a FOUND re-slugged path must be unknown, got "
          f"live={r.get('live')} ({r.get('note')})")
    # The flag itself, not only what the caller does with it.
    with mock.patch.object(sys.modules[__name__], "post", lambda *a, **k: (0, "")):
        check(workday_reslug("nvidia", "wd5", "S", "job/x/y_JR2391853") == (None, False),
              "an unreadable search must report searched=False")
    with mock.patch.object(sys.modules[__name__], "post",
                           lambda *a, **k: (200, json.dumps({"jobPostings": []}))):
        check(workday_reslug("nvidia", "wd5", "S", "job/x/y_JR2391853") == (None, True),
              "a clean empty search must report searched=True")
    # No req id in the path means there was nothing to search for, so nothing was checked.
    with mock.patch.object(sys.modules[__name__], "post",
                           lambda *a, **k: (200, json.dumps({"jobPostings": []}))):
        check(workday_reslug("nvidia", "wd5", "S", "job/no-id-here") == (None, False),
              "an unextractable req id must report searched=False, not a clean absence")

    # ── One walker for every Workday search (reslug, front ends, nvidia-liveness) ──
    # The re-slug path compared `rid in externalPath` and read one page of twenty as a
    # clean absence, both of which workday_by_req had already stopped doing.
    def walk(pages, rid="R12345"):
        """workday_search against a tenant serving one (postings, total) per offset."""
        def served(_u, payload):
            page = payload["offset"] // WD_SEARCH_LIMIT
            postings, total = pages[page] if page < len(pages) else ([], None)
            body = {"jobPostings": postings}
            if total is not None:
                body["total"] = total
            return 200, json.dumps(body)
        return workday_search("https://t.wd1.myworkdayjobs.com/wday/cxs/t/S", rid, send=served)

    def wdp(tail):
        return {"externalPath": f"/job/X/Role_{tail}"}

    def fill(n, tag):
        return [wdp(f"R9{tag}{i:04d}") for i in range(n)]

    check(walk([([wdp("R123456")], None)]) == (None, True),
          "a LONGER requisition must not satisfy a shorter one in the re-slug search")
    check(walk([(fill(20, 1), None), ([wdp("R12345")], None)]) == ("job/X/Role_R12345", True),
          "a requisition ranked onto page 2 must still be found by the re-slug search")
    check(walk([(fill(20, i), 500) for i in range(WD_SEARCH_PAGES)]) == (None, False),
          "a walk that hits its bound with results outstanding is not a clean absence")
    check(walk([(fill(5, 1), 50)]) == (None, False),
          "a tenant serving fewer results than its own total is not a clean absence")
    # Disney-style bare numbers: the shared pattern refuses them on purpose, so a reader
    # built on it alone could never match one, and every walk closed the row.
    check(walk([([wdp("10414222-1")], None)], rid="10414222") == ("job/X/Role_10414222-1", True),
          "a bare-number requisition must be matched by the same rule on both sides")
    check(walk([([wdp("104142220")], None)], rid="10414222") == (None, True),
          "a longer bare number is a different requisition")
    # Cotality-style REQ ids, which the shared pattern cannot read past the letters.
    check(walk([([wdp("REQ19072-1")], None)], rid="REQ19072") == ("job/X/Role_REQ19072-1", True),
          "a REQ-prefixed requisition must be matched by the same rule on both sides")
    check(walk([([wdp("REQ190720")], None)], rid="REQ19072") == (None, True),
          "a longer REQ number is a different requisition")
    check(workday_req("job/United-States/Senior-QA_REQ19351") == "REQ19351",
          "a REQ-prefixed id must be readable off a Workday path")
    # Snap's quarterly evergreen codes, and the guard that keeps a title word out.
    check(workday_req("job/Palo-Alto-California/MLE--Level-5_Q426SWEML5-1") == "Q426SWEML5",
          "an evergreen alphanumeric id must be readable, facet suffix dropped")
    check(walk([([wdp("H226SWEGML3")], None)], rid="H226SWEGML5") == (None, True),
          "a sibling evergreen id is a different requisition")
    check(workday_req("job/X/Senior_Engineer") is None,
          "a tail with no digit is a title fragment, never an id")
    # Codex counterexamples, 2026-10-27: the loose reader must read only the posting
    # segment, or a location token or a fragment becomes the id that closes a live row.
    check(workday_req("job/US_CA2026/Role_H226SWEGML5") == "H226SWEGML5",
          "a location segment's token must never be read as the requisition")
    check(workday_req("job/US/Role_NoId#panel_ABC123") is None,
          "a fragment must never supply the requisition")
    check(walk([([{"externalPath": "/job/US_CA2026/Role_H226SWEGML5"}], None)],
               rid="H226SWEGML5") == ("job/US_CA2026/Role_H226SWEGML5", True),
          "the search side must find the posting whatever its location segment holds")
    check(workday_req("job/X/Role_ABC123-456") is None,
          "a hyphenated tail that may be one id is not read as a shorter one")
    check(walk([([{}], 1)], rid="H226SWEGML5") == (None, False),
          "a search result with no path is unread, so the absence is not clean")
    # An id the reader cannot read off a path can never be matched, so a walk for it
    # proves nothing and must not report a clean absence.
    check(walk([([], 0)], rid="Engineer") == (None, False),
          "an id no posting path could carry must not report a clean search")
    with mock.patch.object(sys.modules[__name__], "post",
                           lambda *a, **k: (200, json.dumps({"jobPostings": [wdp("10414222")]}))):
        check(workday_reslug("disney", "wd5", "S", "job/x/Role_10414222") == ("job/X/Role_10414222", True),
              "the re-slug path must read a bare-number requisition off its own path")

    # ── BUG 9: only 404 counted as a closure, and 410 Gone is the stronger word ──
    # 410 means the resource existed and was permanently removed, which is a MORE
    # explicit statement than 404, and it was reaching unresolved() as "not retrievable".
    # Measured 2026-09-20: careers.blizzard.com answers 410 for R095439 and
    # careers.adobe.com answers 410 for R134478 and R160381.
    check(unresolved(410) is False, "HTTP 410 Gone is a closure, not a failed read")
    check(unresolved(404) is False, "HTTP 404 must still be a closure")
    check(gone_note(410) == "closed (HTTP 410)",
          f"the note must agree with the verdict: {gone_note(410)!r}")
    check("not retrievable" == gone_note(500),
          f"a 500 is still not retrievable: {gone_note(500)!r}")
    # The six shared call sites, exactly as the 404 loop above covers them. The note is
    # checked too, because live=False under the words "not retrievable" is a verdict
    # nobody downstream would trust or act on.
    for url, ats in (("https://jobs.lever.co/magnopus/3f63e800-a195-3071-ffbc-5586041c6472",
                      "lever"),
                     ("https://apply.workable.com/panorama-education/j/9200125A8B/",
                      "workable"),
                     ("https://explore.jobs.netflix.net/careers/job/712200781859-x",
                      "netflix"),
                     ("https://jobs.smartrecruiters.com/Experian/postings/757675447924470",
                      "smartrecruiters"),
                     ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
                      "/job/US-CA-Remote/X_JR2391853", "workday"),
                     ("https://jobs.lionsgate.com/Lionsgate/job/Santa-Monica-CA/1104510032/",
                      "successfactors")):
        r = with_fetch(lambda *a, **k: (410, ""), url)
        check(r.get("ats") == ats and r.get("live") is False,
              f"{ats}: HTTP 410 must be a closure, got live={r.get('live')}")
        check("closed" in (r.get("note") or ""),
              f"{ats}: a 410 closure must say so: {r.get('note')!r}")
    # Apple reads its own detail page rather than an API, and a 410 there used to fall
    # through to "re-check the parser before trusting a verdict".
    r = with_fetch(lambda *a, **k: (410, ""),
                   "https://jobs.apple.com/en-us/details/275158197-0670/lead-dev")
    check(r.get("ats") == "apple" and r.get("live") is False,
          f"apple: HTTP 410 must be a closure, got live={r.get('live')}")
    # Apple answers a retired posting with HTTP 200 and records the 404 in its router's
    # hydration data instead. That is a closure; the same error on another route is not,
    # and a page with neither stays unknown.
    def _apple_shell(errors):
        return (200, '<script>window.__staticRouterHydrationData = JSON.parse("'
                + ('{"loaderData":{"root":{}},"actionData":null,"errors":' + errors + '}')
                .replace('"', '\\"') + '");</script>')
    AP = "https://jobs.apple.com/en-us/details/275158197-0670/lead-dev"
    r = with_fetch(lambda *a, **k: _apple_shell(
        '{"jobDetails":{"status":404,"statusText":"","__type":"RouteErrorResponse"}}'), AP)
    check(r.get("live") is False,
          f"apple: a jobDetails 404 in the router data must close, got {r.get('live')}")
    r = with_fetch(lambda *a, **k: _apple_shell('{"search":{"status":404}}'), AP)
    check(r.get("live") is None,
          f"apple: a 404 on another route must not close, got {r.get('live')}")
    r = with_fetch(lambda *a, **k: _apple_shell("null"), AP)
    check(r.get("live") is None,
          f"apple: a shell with no error and no jobsData stays unknown, got {r.get('live')}")
    # Greenhouse keeps its guessed-slug ambiguity for 410 as well. A 410 on a board that
    # EXISTS is a closure; a 410 reached through a guessed slug where no board exists is
    # a bad guess, and closing on it is the SentinelOne failure with a different number.
    def _gh410(page="<html>a careers page naming no ATS at all</html>"):
        def _f(url, *a, **k):
            return (410, "") if "boards-api.greenhouse.io" in url else (200, page)
        return _f
    r = with_fetch(_gh410(), "https://job-boards.greenhouse.io/cresta/jobs/5055750430")
    check(r.get("live") is False and r.get("status") == 410,
          f"greenhouse: a 410 on a named board is a closure: {r.get('live')} / {r.get('note')}")
    r = with_fetch(_gh410(), "https://careers.no-such-company-exists-here.com/job/1194374/x")
    check(r.get("live") is None,
          f"greenhouse: a 410 on a GUESSED slug with no board is not a closure: "
          f"{r.get('live')} / {r.get('note')}")

    # ── BUG 10: a host with no adapter was a permanent dead end ──────────────
    # "no API for this host" is honest and it was also terminal: nothing ever looked at
    # those rows again. Seven dashboard rows were unclassifiable this way on 2026-09-20
    # and three of them were permanently gone, one carried at 4.1 for weeks.
    NOADAPTER = "https://jobs.ea.com/en_US/careers/JobDetail/Senior-Tools-Engineer/212777"
    for st in (404, 410):
        r = with_fetch(lambda *a, _s=st, **k: (_s, ""), NOADAPTER)
        check(r.get("ats") == "unsupported" and r.get("live") is False,
              f"an unadapted host answering {st} must be closed, got live={r.get('live')}")
        check(str(st) in (r.get("note") or ""),
              f"the closure must name the status it rests on: {r.get('note')!r}")
    # THE DANGEROUS DIRECTION. A 200 from one of these hosts proves nothing: they are
    # client-rendered careers shells and they serve the same 200 for a retired req as for
    # a live one, which is exactly why they have no adapter. Four of the seven rows
    # measured on 2026-09-20 answered 200 and their true state is still unknown. This
    # tool may only ever retire, never promote.
    for label, st, body in (("a 200 with a full page", 200, "<html>a careers shell</html>"),
                            ("a 200 with an empty body", 200, ""),
                            ("a redirect", 302, ""),
                            ("a WAF 403", 403, ""),
                            ("a rate limit", 429, ""),
                            ("a server error", 500, "")):
        r = with_fetch(lambda *a, _s=st, _b=body, **k: (_s, _b), NOADAPTER)
        check(r.get("live") is None,
              f"an unadapted host: {label} must stay unknown, got live={r.get('live')}")
        check(r.get("live") is not True,
              f"an unadapted host must NEVER be reported live: {label} gave "
              f"live={r.get('live')}")
    # A network failure or a timeout is fetch()'s 0. Nothing was read, so nothing is known,
    # and a probe that cannot complete must not read as a removal.
    r = with_fetch(lambda *a, **k: (0, ""), NOADAPTER)
    check(r.get("live") is None,
          f"an unadapted host: a timeout must be unknown, got live={r.get('live')}")
    # The probe asks one question of a page that may be a heavy client-rendered shell, so
    # it must not sit on the adapters' full budget while doing it.
    seen = {}

    def _timed(url, *a, **k):
        seen["timeout"] = k.get("timeout")
        return 200, ""
    with_fetch(_timed, NOADAPTER)
    check(seen.get("timeout") is not None and seen["timeout"] < 25,
          f"the last-resort probe must pass a short timeout, got {seen.get('timeout')!r}")
    # urllib follows redirects and curl does not, so without -L the fallback transport
    # answered a different question from the primary one, and this verdict IS the status.
    # The needle is BUILT rather than written, because the first spelling of this case
    # found itself in the source and stayed green with the flag deleted. A case that
    # cannot fail is not a case.
    check('"curl", "-s' + 'L"' in _src,
          "the curl fallback must follow redirects, or the two transports answer "
          "different questions and this verdict is the status code")

    # ── BUG 11: several adapterless hosts are Workday front ends ─────────────
    # careers.blizzard.com is the human face of xboxgaming/Blizzard_External_Careers and
    # careers.adobe.com of adobe/external_experienced. The req id is in the URL path and
    # resolves through the tenant's CXS search like any other Workday req, so these rows
    # deserve a real verdict rather than a status code. Read from the FILE, not from a
    # constant: asserting against a hardcoded tenant would pass with the lookup deleted.
    BLZ = "https://careers.blizzard.com/global/en/job/R095439/Senior-Manager-Cinematics"
    check(portal_workday(BLZ) == ("Blizzard Entertainment", "xboxgaming", "wd1",
                                  "Blizzard_External_Careers"),
          f"portals.yml must yield the Blizzard tenant for careers.blizzard.com, "
          f"got {portal_workday(BLZ)}")
    check(portal_workday("https://careers.adobe.com/us/en/job/R134330/x")[1:]
          == ("adobe", "wd5", "external_experienced"),
          f"portals.yml must yield the Adobe tenant: {portal_workday('https://careers.adobe.com/x')}")
    check(portal_workday("https://job-boards.greenhouse.io/cresta/jobs/5055750430") is None,
          "an ATS host must yield no tenant")
    check(portal_workday("https://careers.no-such-company-exists-here.com/job/R185011") is None,
          "an unknown company must yield no tenant")
    # A wrong tenant is not a wasted request the way a wrong Greenhouse slug is: its
    # search runs cleanly, finds nothing and RETIRES a live req. So two tenants matching
    # one host must refuse rather than pick, and the guard is tested on its own because
    # the file happens not to contain such a pair today.
    TWO = [dict(label="Acme Games", keys={"acme"}, loose={"acme"}, slugs=[],
                workday=("acmeone", "wd1", "External")),
           dict(label="Acme Studios", keys={"acme"}, loose={"acme"}, slugs=[],
                workday=("acmetwo", "wd5", "Careers"))]
    with mock.patch.object(sys.modules[__name__], "portals_index", lambda: TWO):
        check(portal_workday("https://careers.acme.com/job/R185011") is None,
              "two tenants matching one host must refuse to guess between them")
    # Two entries recording the SAME tenant are not an ambiguity, they are a duplicate
    # poll, and portals.yml carries one today (two Autodesk entries, both autodesk/Ext).
    with mock.patch.object(sys.modules[__name__], "portals_index",
                           lambda: [TWO[0], dict(TWO[0], label="Acme Games (EU)")]):
        check(portal_workday("https://careers.acme.com/job/R185011")
              == ("Acme Games", "acmeone", "wd1", "External"),
              "two entries recording one tenant must still resolve")
    with mock.patch.object(sys.modules[__name__], "portals_index", lambda: TWO[:1]):
        check(portal_workday("https://careers.acme.com/job/R185011")
              == ("Acme Games", "acmeone", "wd1", "External"),
              "one tenant matching one host must resolve")

    WD_HIT = json.dumps({"jobPostings": [
        {"externalPath": "/job/Irvine/Senior-Manager-Cinematics_R095439"}]})
    WD_LIVE = json.dumps({"jobPostingInfo": {
        "title": "Senior Manager, Cinematics", "canApply": True,
        "location": "Irvine, California", "additionalLocations": ["US, CA, Remote"],
        "jobDescription": "<p>Cinematics TD leadership. $200,000 - $250,000</p>"}})

    def with_tenant(search, detail=(200, WD_LIVE), url=BLZ):
        """The tenant search answers `search`; the CXS detail path answers `detail`."""
        def _f(u2, *a, **k):
            return detail if "/wday/cxs/" in u2 else (200, "<html>front end</html>")
        with mock.patch.object(sys.modules[__name__], "fetch", _f), \
             mock.patch.object(sys.modules[__name__], "post", lambda *a, **k: search):
            return resolve(url)

    r = with_tenant((200, WD_HIT))
    check(r.get("ats") == "workday" and r.get("live") is True,
          f"a Workday-backed host must resolve through its tenant: {r.get('live')} / "
          f"{r.get('note')}")
    check(r.get("title") == "Senior Manager, Cinematics",
          f"the tenant verdict must carry the posting, not just a status: {r.get('title')!r}")
    # The secondary-location rule every adapter in this file has had to learn at least
    # once. This one gets it by sharing workday_record() rather than by remembering to.
    check("US, CA, Remote" in (r.get("location") or ""),
          f"the front-end path dropped additionalLocations: {r.get('location')!r}")
    check(r.get("pay") == ["$200,000 - $250,000"],
          f"the front-end path dropped the band: {r.get('pay')}")
    # A clean search that finds nothing is the evidence this closes on, and it is the
    # verdict that matched the observed 410 for R095439 on 2026-09-20.
    r = with_tenant((200, json.dumps({"jobPostings": []})))
    check(r.get("live") is False and "= closed" in (r.get("note") or ""),
          f"a clean tenant search finding nothing is a closure: {r.get('live')} / "
          f"{r.get('note')}")
    # ...and a search that did NOT run hands the question back to the status probe rather
    # than retiring the row. Same rule as workday_reslug and inbox-liveness: an absent id
    # is evidence only when the board was read cleanly.
    for label, res in (("transport failure", (0, "")),
                       ("tenant refused the query", (422, "")),
                       ("server error", (500, "")),
                       ("200 but unparseable", (200, "<html>WAF</html>")),
                       ("200 with no jobPostings key", (200, '{"total": 0}'))):
        r = with_tenant(res)
        check(r.get("live") is None,
              f"{label}: an unread tenant search must not close the row, got "
              f"live={r.get('live')} ({r.get('note')})")
    # The req was found but its detail record could not be read. Found on the board is
    # not the same as read, and bool(canApply) off an empty record answers CLOSED.
    for label, detail in (("a 403 on the detail path", (403, "")),
                          ("an empty nested record", (200, '{"jobPostingInfo": {}}'))):
        r = with_tenant((200, WD_HIT), detail=detail)
        check(r.get("live") is None,
              f"{label}: the posting was not read, so liveness is unknown, got "
              f"live={r.get('live')}")
    # A Workday-backed host with no requisition id in the URL has nothing to search for,
    # so it must fall through to the probe rather than invent a query.
    r = with_tenant((200, json.dumps({"jobPostings": []})),
                    url="https://careers.blizzard.com/global/en/search")
    check(r.get("ats") == "unsupported" and r.get("live") is None,
          f"no req id means no tenant query: {r.get('ats')} / {r.get('live')}")
    # Salesforce's front end lower-cases the id (/en/jobs/jr343369/), which the shared
    # pattern misses because the sweeps only ever read it off a CXS externalPath.
    check(bool(WD_REQ_ID.search("https://careers.salesforce.com/en/jobs/jr343369/")),
          "a lower-cased front-end req id must still be found")
    # The pattern is READ from the one sanctioned Python copy, not spelled again. This is
    # what keeps this consumer inside the equality assertion pipeline-audit.mjs already
    # makes between workday-sweep.py and req-id-core.mjs.
    _sweep = open(os.path.join(_HERE, "workday-sweep.py"), encoding="utf-8",
                  errors="replace").read()
    _m = re.search(r'REQ_ID = re\.compile\(\s*r"([^"]+)"\s*\)', _sweep)
    check(bool(_m) and WD_REQ_ID.pattern == _m.group(1),
          "the requisition pattern must be the one in workday-sweep.py, not a fifth copy")
    check("JR" in WD_REQ_ID.pattern and "WD" in WD_REQ_ID.pattern,
          f"the pattern read from workday-sweep.py looks wrong: {WD_REQ_ID.pattern!r}")

    # ── Rippling and Gem (2026-10-29) ────────────────────────────────────────────────
    # Both answer 404 on the posting endpoint for a retired posting AND for a board slug
    # that does not exist, so a 404 closes only when the board listing agrees. Every case
    # below runs offline through a fake fetch() and a fake post().
    def with_net(routes, url, gql=(0, "")):
        fake_fetch = lambda u, *a, **k: routes.get(u, (404, ""))
        fake_post = lambda u, *a, **k: gql
        with mock.patch.object(sys.modules[__name__], "fetch", fake_fetch), \
             mock.patch.object(sys.modules[__name__], "post", fake_post):
            return resolve(url)

    # ── Oracle Recruiting Cloud (2026-11-02) ──
    O_URL = "https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/900001/"
    O_API = ("https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
             "recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=%22900001%22")
    _o = lambda **kw: json.dumps({"items": [{
        "Id": "900001", "Title": "Principal AI/LLM Agent Architect", "PrimaryLocation": "United States",
        "secondaryLocations": [{"Name": "California, United States"}],
        "ExternalDescriptionStr": "<p>Remote. Build agents.</p>",
        "ExternalQualificationsStr": "<p>US: Hiring Range in USD from: $96,800 to $251,600 per annum</p>",
        "ExternalPostedEndDate": None, **kw}]})
    r = with_net({O_API: (200, _o())}, O_URL)
    check(r.get("ats") == "oracle-hcm" and r.get("live") is True
          and r.get("title") == "Principal AI/LLM Agent Architect"
          and "California, United States" in (r.get("location") or "")
          and r.get("pay") == ["$96,800 to $251,600"],
          f"oracle-hcm: a served record reads live with title, every location and the band: {r}")
    r = with_net({O_API: (200, json.dumps({"items": []}))}, O_URL)
    check(r.get("live") is None, f"oracle-hcm: an empty feed closes nothing: {r.get('live')}")
    r = with_net({O_API: (200, _o(Id="999"))}, O_URL)
    check(r.get("live") is None, f"oracle-hcm: another requisition's record is not this one: {r.get('live')}")
    r = with_net({O_API: (200, _o(ExternalPostedEndDate="2001-01-01T00:00:00+00:00"))}, O_URL)
    check(r.get("live") is False, f"oracle-hcm: a past posted end date is not live: {r.get('live')}")

    RU = "a2acbe6f-e43e-c9c2-1aef-4c03864e893f"
    R_URL = f"https://ats.rippling.com/cerby/jobs/{RU}"
    R_API = f"{RIPPLING_API}/cerby/jobs/{RU}"
    R_BOARD = f"{RIPPLING_API}/cerby/jobs"
    _r_rec = lambda **kw: json.dumps({
        "uuid": RU, "name": "Staff AI Engineer, Agentic Automation", "companyName": "Cerby",
        "description": {"company": "<p>About Cerby</p>", "role": "<p>Build agents.</p>"},
        "workLocations": ["San Francisco, CA", "Remote (United States)"],
        "payRangeDetails": [], **kw})
    _r_board = lambda *ids: json.dumps([
        {"uuid": i, "name": "X", "workLocation": {"label": "Remote (United States)"}}
        for i in ids])
    OTHER = ["146dd421-0b8c-4d64-bf8d-69eaa52d0388", "310320f4-98fa-438b-83d9-7d1a0c6468c6"]

    r = with_net({R_API: (200, _r_rec())}, R_URL)
    check(r.get("ats") == "rippling" and r.get("live") is True
          and r.get("title") == "Staff AI Engineer, Agentic Automation",
          f"rippling: a posting record must read live: {r.get('live')} / {r.get('note')}")
    check(r.get("company") == "Cerby", f"rippling: companyName is the employer: {r.get('company')}")
    check("Remote (United States)" in (r.get("location") or "") and r.get("remote_txt") is True,
          f"rippling: every work location must be folded in, remote included: {r.get('location')}")
    check("Build agents" in (r.get("jd") or ""), "rippling: the role description is the JD")
    # A locale prefix is the same posting.
    r = with_net({R_API: (200, _r_rec())}, f"https://ats.rippling.com/en-US/cerby/jobs/{RU}")
    check(r.get("live") is True and r.get("org") == "cerby",
          f"rippling: a /en-US/ url must route to the same board: {r.get('org')}")
    # Pay: one band is the band; ranges per location are never merged.
    band = lambda lo, hi, loc, cur="USD", fr="YEAR": dict(
        rangeStart=lo, rangeEnd=hi, currency=cur, frequency=fr, location=loc)
    r = with_net({R_API: (200, _r_rec(payRangeDetails=[band(180000, 220000, "San Francisco, CA")]))},
                 R_URL)
    check(r.get("pay") == ["$180,000 - $220,000"],
          f"rippling: a single structured band must reach pay: {r.get('pay')}")
    p, s, has = rippling_pay([band(180000, 220000, "San Francisco, CA"),
                              band(150000, 190000, "Austin, TX")], ["San Francisco, CA"])
    check(p == ["$180,000 - $220,000"] and has and "Austin" in (s or ""),
          f"rippling: of several bands, the one whose place EQUALS the posting's is its band: {p}")
    p, s, has = rippling_pay([band(180000, 220000, "San Francisco, CA"),
                              band(150000, 190000, "Remote (United States)")],
                             ["San Francisco, CA", "Remote (United States)"])
    check(p == [] and has and "150,000" in (s or "") and "220,000" in (s or ""),
          f"rippling: two bands that both fit must leave pay empty, both in the summary: {p} / {s}")
    p, _, has = rippling_pay([band(200000, 250000, "London", cur="GBP")], ["London"])
    check(p == [] and has, f"rippling: a non-USD band is refused, not read as dollars: {p}")
    p, _, _ = rippling_pay([band(60, 80, "Remote (United States)", fr="HOUR")], [])
    check(p == ["$60.00 - $80.00 per hour"], f"rippling: an hourly band is labelled hourly: {p}")
    # Unread answers are unknown, never a verdict.
    for label, res in (("an empty object", (200, "{}")),
                       ("an error object", (200, '{"ok": false, "error": "x"}')),
                       ("a server error", (500, "")),
                       ("a transport failure", (0, ""))):
        r = with_net({R_API: res, R_BOARD: (200, _r_board(*OTHER))}, R_URL)
        check(r.get("live") is None,
              f"rippling: {label} must be unknown, got live={r.get('live')} ({r.get('note')})")
    r = with_net({R_API: (200, _r_rec(uuid=OTHER[0]))}, R_URL)
    check(r.get("live") is None, f"rippling: another posting's record is not this one: {r.get('live')}")
    # The closure, and the three shapes that must NOT close.
    r = with_net({R_API: (404, ""), R_BOARD: (200, _r_board(*OTHER))}, R_URL)
    check(r.get("live") is False,
          f"rippling: a 404 the clean board agrees with must close: {r.get('live')} ({r.get('note')})")
    r = with_net({R_API: (404, ""), R_BOARD: (404, "")}, R_URL)
    check(r.get("live") is None,
          f"rippling: a 404 with no board (a wrong slug answers 404 too) must be unknown: "
          f"{r.get('live')}")
    r = with_net({R_API: (404, ""), R_BOARD: (200, "[]")}, R_URL)
    check(r.get("live") is None, f"rippling: an empty board closes nothing: {r.get('live')}")
    r = with_net({R_API: (404, ""), R_BOARD: (200, _r_board(RU, *OTHER))}, R_URL)
    check(r.get("live") is None,
          f"rippling: a board still listing the id disagrees with the 404, so unknown: {r.get('live')}")
    # Codex 2026-10-29: a listing with a record the reader cannot identify is not a full read.
    partial = json.dumps(json.loads(_r_board(*OTHER)) + [{"name": "no uuid here"}])
    r = with_net({R_API: (404, ""), R_BOARD: (200, partial)}, R_URL)
    check(r.get("live") is None,
          f"rippling: a board with an unidentifiable record closes nothing: {r.get('live')}")
    check(not RIPPLING_URL.search(f"https://ats.rippling.com/cerby/jobs/{RU}garbage"),
          "rippling: a uuid with trailing characters is not that posting")

    GID = "am9icG9zdDp7LtWwyt-ZLX3N-M7SHGRV"
    G_URL = f"https://jobs.gem.com/nominal/{GID}"
    G_API = f"{GEM_API}/nominal/job_posts/{GID}"
    G_BOARD = f"{GEM_API}/nominal/job_posts/"
    _g_rec = lambda **kw: json.dumps({
        "id": GID, "title": "Staff Research Engineer, Agent Evals", "requisition_id": "R146",
        "content": "<p>Build eval harnesses.</p>", "location": {"name": "New York, United States"},
        "location_type": "in_office",
        "offices": [{"name": "New York, NY", "location": {"name": "New York, United States"}},
                    {"name": "Los Angeles, CA", "location": {"name": "Los Angeles, United States"}}],
        **kw})
    _g_gql = lambda comp=None, ext=GID, locs=(): (200, json.dumps({"data": {
        "oatsExternalJobPosting": {"extId": ext, "compensationHtml": comp,
                                   "locations": list(locs), "job": {"locationType": "IN_OFFICE"}}}}))
    _g_board = lambda *ids: json.dumps([{"id": i, "title": "X"} for i in ids])
    G_OTHER = ["37c9854b-f1ea-4da6-a3f5-51e64923ae08", "am9icG9zdDpL-JNJq5xAAt03bX9HVpDi"]

    r = with_net({G_API: (200, _g_rec())}, G_URL,
                 gql=_g_gql("<h2>Compensation</h2><div>The base pay range for this role is "
                            "$120,000 – $195,000 per year.</div>"))
    check(r.get("ats") == "gem" and r.get("live") is True,
          f"gem: a posting record must read live: {r.get('live')} / {r.get('note')}")
    check("Los Angeles, CA" in (r.get("location") or "")
          and (r.get("location") or "").count("New York") == 1,
          f"gem: offices are folded in, a city named twice is named once: {r.get('location')}")
    check(r.get("pay") == ["$120,000 – $195,000"],
          f"gem: the GraphQL compensation section is the band: {r.get('pay')}")
    check(r.get("req_id") == "R146" and r.get("workplace") == "in_office",
          f"gem: requisition id and workplace are read: {r.get('req_id')} / {r.get('workplace')}")
    # Remote from either source.
    r = with_net({G_API: (200, _g_rec(location_type="remote"))}, G_URL)
    check(r.get("remote_txt") is True and "Remote" in (r.get("location") or ""),
          f"gem: location_type remote must reach the location: {r.get('location')}")
    r = with_net({G_API: (200, _g_rec())}, G_URL,
                 gql=_g_gql(locs=[{"name": "United States", "isRemote": True}]))
    check(r.get("remote_txt") is True and "Remote" in (r.get("location") or ""),
          f"gem: a GraphQL isRemote location must reach the location: {r.get('location')}")
    # GraphQL is the band only: its failure costs the band, never the verdict, and a body
    # band then stands; a record for another posting is not read; two bands are not merged.
    r = with_net({G_API: (200, _g_rec(content="<p>Salary: $200,000 - $250,000</p>"))}, G_URL,
                 gql=(500, ""))
    check(r.get("live") is True and r.get("pay") == ["$200,000 - $250,000"],
          f"gem: a GraphQL failure must leave the REST verdict and the body band: "
          f"{r.get('live')} / {r.get('pay')}")
    r = with_net({G_API: (200, _g_rec())}, G_URL,
                 gql=_g_gql("<p>$300,000 - $400,000</p>", ext=G_OTHER[1]))
    check(r.get("pay") == [] and r.get("comp_summary") is None,
          f"gem: another posting's GraphQL record must not lend its band: {r.get('pay')}")
    r = with_net({G_API: (200, _g_rec())}, G_URL,
                 gql=_g_gql("<p>NYC: $180,000 - $220,000. Austin: $150,000 - $195,000.</p>"))
    check(r.get("pay") == [] and "Austin" in (r.get("comp_summary") or ""),
          f"gem: several bands stay in the summary and are not merged: {r.get('pay')}")
    for label, res in (("an error object", (200, '{"code": 404, "message": "x"}')),
                       ("an empty object", (200, "{}")),
                       ("a server error", (503, ""))):
        r = with_net({G_API: res, G_BOARD: (200, _g_board(*G_OTHER))}, G_URL)
        check(r.get("live") is None,
              f"gem: {label} must be unknown, got live={r.get('live')} ({r.get('note')})")
    r = with_net({G_API: (200, _g_rec(id=G_OTHER[1]))}, G_URL)
    check(r.get("live") is None, f"gem: another posting's record is not this one: {r.get('live')}")
    r = with_net({G_API: (404, ""), G_BOARD: (200, _g_board(*G_OTHER))}, G_URL)
    check(r.get("live") is False,
          f"gem: a 404 the clean board agrees with must close: {r.get('live')} ({r.get('note')})")
    r = with_net({G_API: (404, ""), G_BOARD: (404, "")}, G_URL)
    check(r.get("live") is None, f"gem: a 404 with no board must be unknown: {r.get('live')}")
    r = with_net({G_API: (404, ""), G_BOARD: (200, _g_board(GID, *G_OTHER))}, G_URL)
    check(r.get("live") is None,
          f"gem: a board still listing the id disagrees with the 404, so unknown: {r.get('live')}")
    # Ids are case-sensitive base64url: a lower-cased twin is a different posting.
    r = with_net({G_API: (404, ""), G_BOARD: (200, _g_board(GID.lower(), *G_OTHER))}, G_URL)
    check(r.get("live") is False, f"gem: ids must compare case-sensitively: {r.get('live')}")

    # Both patterns are compiled above resolve(), so the source scan cannot see them.
    check(RIPPLING_URL.pattern.startswith(OUTER_HOST) and GEM_URL.pattern.startswith(OUTER_HOST),
          "the Rippling and Gem patterns must be anchored at the outer host")
    check(wraps_another_url(f"https://tracker.example/r/ats.rippling.com/cerby/jobs/{RU}") is True
          and wraps_another_url(f"https://tracker.example/c?u=jobs.gem.com/nominal/{GID}") is True,
          "a wrapper carrying a Rippling or Gem posting without a scheme is still a wrapper")
    check(wraps_another_url(R_URL) is False and wraps_another_url(G_URL) is False,
          "a plain Rippling or Gem posting url is not a wrapper of itself")
    check(host_keys(R_URL) == set(), "ats.rippling.com is the vendor, never an employer identity")
    return bad, total


def selftest():
    """Route each URL shape and pin the four verdict bugs, WITHOUT hitting the network."""
    import unittest.mock as mock
    global _PORTALS
    # Parse the test fixture, never the user's own file: see portals_path().
    os.environ["CAREER_OPS_PORTALS"] = os.path.join(ROOT, "test-fixtures", "portals.yml")
    _PORTALS = None
    bad = 0
    for url, want in ROUTE_CASES:
        with mock.patch.object(sys.modules[__name__], "fetch", lambda *a, **k: (0, "")), \
             mock.patch.object(sys.modules[__name__], "post", lambda *a, **k: (0, "")):
            got = resolve(url).get("ats")
        if got != want:
            bad += 1
            print(f"FAIL  {url[:74]}\n      routed to {got}, expected {want}")
    print(f"{bad} of {len(ROUTE_CASES)} routing cases failed" if bad
          else f"all {len(ROUTE_CASES)} routing cases pass")
    bbad, btotal = behaviour_cases()
    print(f"{bbad} of {btotal} behaviour cases failed" if bbad
          else f"all {btotal} behaviour cases pass")
    return bad + bbad


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(1 if selftest() else 0)
    if "--stdin" in sys.argv:
        items = json.load(sys.stdin)
    else:
        items = [{"url": a} for a in sys.argv[1:] if not a.startswith("--")]
    out = []
    for n, it in enumerate(items):
        if n:
            # Polite pacing. A few hundred reqs across shared ATS hosts will trip
            # rate limits without it, and a throttled run returns UNKNOWN for the
            # tail, which looks like data rather than an artefact.
            import time as _t
            _t.sleep(0.25)
        if n and n % 50 == 0:
            print(f"  ... {n}/{len(items)}", file=sys.stderr)
        # Belt and braces behind jload(). Every adapter now guards its own parse, but
        # this loop is the only place that knows the other items exist, and an escaping
        # exception here discarded a whole batch before one line printed: the cost of a
        # malformed response was never the bad req, it was the three hundred good ones
        # already resolved and thrown away with it. A req that raises is ONE unknown
        # req. It is reported as unknown rather than swallowed, because "not checked"
        # and "checked and fine" are different answers.
        try:
            r = resolve(it["url"])
        except Exception as e:
            r = dict(ats="error", live=None,
                     note=f"resolver raised {type(e).__name__}: {e}"[:220])
            print(f"  ! {it['url'][:70]} raised {type(e).__name__}; continuing",
                  file=sys.stderr)
        r.update({k: it.get(k) for k in ("role", "source", "score") if it.get(k) is not None})
        r["url"] = it["url"]
        out.append(r)
    if "--json" in sys.argv:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            state = {True: "LIVE  ", False: "CLOSED", None: "UNKNWN"}[r.get("live")]
            print(f"[{state}] {(r.get('title') or r.get('role') or '')[:66]:66s} {(r.get('location') or '')[:48]}")
            if r.get("pay"):
                print(f"          pay {r['pay']}")
            if r.get("note"):
                print(f"          {r['note']}")
