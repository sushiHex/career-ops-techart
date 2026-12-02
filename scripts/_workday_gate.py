#!/usr/bin/env python3
"""Polite access to Workday's CXS endpoints: pace requests, stop when refused, reuse details.

Why this exists (2026-12-02). Workday sits behind Cloudflare, and a tenant that sees too
much traffic from one client answers HTTP 429 with a bot CHALLENGE (`cf-mitigated:
challenge`, an HTML page), not a rate limit with a Retry-After. The sweep earned it three
ways at once:

  1. No memory. Every run fetched every posting's detail record again: 1,553 requests to
     NVIDIA alone, daily, for records that almost never change.
  2. No pause. Those requests went out back to back.
  3. No stop. A refused request was retried five times, and then the next posting was
     tried, so a refused tenant kept receiving hundreds of requests. On 2026-12-01 a re-run
     did that for ten hours and the challenge was still up the next day.

A challenge cannot be waited out inside one run and must never be worked around: it is the
host saying stop. So the fix is to send far fewer requests, send them slowly, and stop at
the first refusal:

  cache      a detail record is reused for TTL_DAYS while its listed title is unchanged;
             a caller may ask for a younger one (the sweep does, for actionable rows)
  pace       at least PACE_S between any two requests, on a monotonic clock
  breaker    the first 429 from a host ends requests to it for this run and sets a
             cool-down that later runs respect, longer on each repeat
  halt       HALT_AFTER hosts in a row refused on their FIRST request stops the run rather
             than collecting a strike from every remaining host
  lock       one sweep at a time (`sweep_lock`), so two runs never share a host

The breaker is keyed on the HOST, which is the conservative reading: one host can serve
two sites, and one site has been seen refused while its neighbour on the same host
answered, so the true scope is unknown. Read history is kept
per SITE, because a clean read of one site says nothing about its neighbour.

A host in cool-down is NOT READ. That is reported with the date of the site's last
complete read, because "nothing new" and "not looked at" must never print the same.

The state file is shared with providers/_workday_gate.mjs (the zero-token scan). Keys:
  { "<host>": {"strikes": n, "until": epoch_s, "refused_at": epoch_s,
               "sites": {"<site base url>": "YYYY-MM-DD"}} }

  python scripts/_workday_gate.py --selftest
  python scripts/_workday_gate.py --status
"""
import contextlib
import datetime
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(ROOT, "data", "workday-throttle.json")
CACHE_PATH = os.path.join(ROOT, "data", "cache", "workday-details.sqlite")
LOCK_PATH = os.path.join(ROOT, "data", "cache", "workday-sweep.lock")

PACE_S = 0.4
TTL_DAYS = 7
# Cool-down after the 1st, 2nd and later refusals in a row. Measured 2026-12-02: a tenant
# challenged around midnight was still challenged 12 hours later while requests continued,
# so the first wait is hours, not minutes.
COOL_S = (6 * 3600, 12 * 3600, 24 * 3600)
HALT_AFTER = 5
THROTTLED = 429
# A lock nobody has touched for this long belongs to a run that died.
LOCK_STALE_S = 30 * 60
LOCK_BEAT_S = 60


class GateStateError(RuntimeError):
    """The cool-down file exists and cannot be read. Opening every host on that evidence
    would send requests to the very hosts the file says to leave alone."""


class SweepBusy(RuntimeError):
    """Another sweep holds the lock."""


def host_of(url):
    """The Workday host a request goes to: the unit the breaker is keyed on."""
    return urllib.parse.urlsplit(url).netloc.lower()


def read_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise GateStateError(f"{path} is unreadable ({exc}); fix or delete it before "
                             f"sweeping") from exc
    if not isinstance(data, dict):
        raise GateStateError(f"{path} does not hold an object; fix or delete it")
    return data


@contextlib.contextmanager
def sweep_lock(path=LOCK_PATH, now=time.time):
    """Hold the one-sweep lock, or raise SweepBusy. (scripts/hooks/rebuild_boards_hook.py
    keeps a second O_EXCL lock of the same shape; a fix to one belongs in both.)

    A lock untouched for LOCK_STALE_S is a
    dead run's and is taken over; liveness is the file's age, never a signal to a pid
    (on Windows os.kill(pid, 0) terminates the process)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = now() - os.path.getmtime(path)
        except OSError:
            age = 0
        if age < LOCK_STALE_S:
            raise SweepBusy(f"another Workday sweep is running (lock {path}, touched "
                            f"{age / 60:.0f} min ago)")
        os.remove(path)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    try:
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)


class Gate:
    """One run's view of the hosts: who may be asked, how fast, and what is already known."""

    def __init__(self, send, state_path=STATE_PATH, cache_path=CACHE_PATH, pace=PACE_S,
                 ttl_days=TTL_DAYS, now=time.time, sleep=time.sleep, mono=time.monotonic,
                 read_cache=True, respect_cooldown=True, lock_path=None):
        self.send, self.pace, self.ttl = send, pace, ttl_days * 86400
        # Pacing runs on a monotonic clock: a wall-clock correction must not turn a
        # 0.4-second pause into an hours-long sleep.
        self.now, self.sleep, self.mono = now, sleep, mono
        self.state_path, self.respect = state_path, respect_cooldown
        self.state = read_state(state_path)
        self.dirty = set()          # hosts THIS run changed; only they are written back
        self.tripped = set()        # hosts refused during THIS run
        self.door_refusals = 0      # first requests refused in a row
        self.asked = set()          # hosts that have been sent at least one request
        self.last_sent = None
        self.sent = self.cache_hits = 0
        # read_cache=False (--fresh) still WRITES, so the next run has the fresh records.
        self.read_cache = read_cache
        self.db = self._open_cache(cache_path) if cache_path else None
        self.lock_path, self.lock_beat = lock_path, self.mono()
        # inbox-liveness calls the walker from a thread pool. One request at a time is the
        # point of pacing anyway, so the whole request, and each cache call, is serialised.
        self._mutex = threading.RLock()

    # ---- state ---------------------------------------------------------------------
    def _save_state(self):
        """Write back only the hosts this run changed, onto what is on disk NOW. A sweep
        that loaded the file an hour ago must not erase a refusal another program has
        recorded since."""
        disk = read_state(self.state_path)
        for host in self.dirty:
            disk[host] = self.state[host]
        self.state = disk
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        tmp = f"{self.state_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(disk, f, indent=1, sort_keys=True)
        os.replace(tmp, self.state_path)
        # Saved. A host stays dirty only until its record is on disk; kept dirty, a later
        # save would write this run's old record over a refusal another client recorded
        # since (review, PR 20).
        self.dirty.clear()

    def cooling_until(self, host):
        """Epoch seconds until which `host` must not be asked, or 0."""
        if not self.respect:
            return 0
        until = (self.state.get(host) or {}).get("until", 0) or 0
        return until if until > self.now() else 0

    def last_ok(self, host, site):
        return ((self.state.get(host) or {}).get("sites") or {}).get(site, "")

    @property
    def halted(self):
        return self.door_refusals >= HALT_AFTER

    def refusal(self, host):
        """Why `host` must not be asked right now, or None. The one statement of the stop
        conditions: the request path and the caller's report both read it."""
        until = self.cooling_until(host)
        if until:
            return f"cool-down, {describe_cooldown(until, self.now())} left"
        if host in self.tripped:
            return "refused earlier in this run"
        if self.halted:
            return (f"run stopped after {HALT_AFTER} hosts in a row refused their first "
                    f"request")
        return None

    def _trip(self, host, first):
        if host in self.tripped:
            return
        self.tripped.add(host)
        if first:
            self.door_refusals += 1
        rec = self.state.setdefault(host, {})
        strikes = min(int(rec.get("strikes", 0) or 0), len(COOL_S) - 1)
        rec["until"] = self.now() + COOL_S[strikes]
        rec["strikes"] = strikes + 1          # saturates: the wait is capped, so is this
        rec["refused_at"] = self.now()
        self.dirty.add(host)
        self._save_state()

    def mark_complete(self, host, site):
        """Record a full, clean read of one SITE. The host's strikes and cool-down clear
        because it answered a whole walk; the read date belongs to the site alone."""
        rec = self.state.setdefault(host, {})
        rec.update(strikes=0, until=0)
        rec.setdefault("sites", {})[site] = datetime.date.fromtimestamp(self.now()).isoformat()
        self.dirty.add(host)
        self._save_state()

    # ---- requests ------------------------------------------------------------------
    def request(self, url, data=None):
        """(ok, status, body) in the transport's shape. A refused or cooling host, and any
        host once the run has halted, answers THROTTLED without a request being sent."""
        with self._mutex:
            return self._request(url, data)

    def _request(self, url, data):
        host = host_of(url)
        if self.refusal(host):
            return False, THROTTLED, None
        if self.last_sent is not None:
            wait = self.pace - (self.mono() - self.last_sent)
            if wait > 0:
                self.sleep(wait)
        first = host not in self.asked
        self.asked.add(host)
        ok, st, body = self.send(url, data)
        self.last_sent = self.mono()
        self.sent += 1
        if self.lock_path and self.mono() - self.lock_beat > LOCK_BEAT_S:
            self.lock_beat = self.mono()
            with contextlib.suppress(OSError):
                os.utime(self.lock_path, None)
        if st == THROTTLED:
            self._trip(host, first)
        elif first:
            # Any other answer at the door, a 200 or a 422 alike, breaks the run of
            # refusals: the counter is for refusals IN A ROW.
            self.door_refusals = 0
        return ok, st, body

    # ---- detail cache --------------------------------------------------------------
    def _open_cache(self, path):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            db = sqlite3.connect(path, timeout=5, check_same_thread=False)
            # One commit per stored record is an fsync each under the default journal:
            # about 1,550 of them on a first NVIDIA run. WAL makes each one cheap and keeps
            # every record a killed run had already stored.
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("CREATE TABLE IF NOT EXISTS detail (url TEXT PRIMARY KEY, title TEXT, "
                       "fetched REAL, info BLOB)")
            return db
        except (sqlite3.Error, OSError):
            return None             # the cache is an economy, never a requirement

    def cached(self, url, title="", max_age=None):
        """(info, age_seconds) for `url`, or None when it is absent, older than the TTL or
        `max_age`, dated in the future, or stored under a different listed title."""
        if not self.db or not self.read_cache:
            return None
        try:
            with self._mutex:
                row = self.db.execute("SELECT title, fetched, info FROM detail WHERE url = ?",
                                      (url,)).fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        was, fetched, blob = row
        age = self.now() - fetched
        limit = self.ttl if max_age is None else min(self.ttl, max_age)
        if age < 0 or age > limit or (title and was and title != was):
            return None
        try:
            info = json.loads(zlib.decompress(blob).decode("utf-8"))
        except (ValueError, zlib.error):
            return None
        self.cache_hits += 1
        return info, age

    def store(self, url, title, info):
        if not self.db or not info:
            return
        blob = zlib.compress(json.dumps(info, ensure_ascii=False).encode("utf-8"))
        try:
            with self._mutex:
                self.db.execute("INSERT OR REPLACE INTO detail (url, title, fetched, info) "
                                "VALUES (?, ?, ?, ?)", (url, title or "", self.now(), blob))
                self.db.commit()
        except sqlite3.Error:
            pass

    def close(self):
        if self.db:
            self.db.close()
            self.db = None


def describe_cooldown(until, now=None):
    left = max(0, until - (now if now is not None else time.time()))
    return f"{left / 3600:.1f} h" if left >= 3600 else f"{left / 60:.0f} min"


def _status():
    try:
        state = read_state(STATE_PATH)
    except GateStateError as exc:
        print(exc)
        return 3
    if not state:
        print("no Workday host has been refused or completed yet")
        return 0
    now = time.time()
    for host, rec in sorted(state.items()):
        until = rec.get("until", 0) or 0
        cool = f"COOL-DOWN, {describe_cooldown(until, now)} left" if until > now else "open"
        sites = rec.get("sites") or {}
        last = max(sites.values()) if sites else "never"
        print(f"  {host:46s} {cool:28s} last complete read {last}  strikes {rec.get('strikes', 0)}")
    return 0


def _selftest():
    import tempfile
    fails = []

    def check(name, cond):
        print(f"  {'ok  ' if cond else 'FAIL'} {name}")
        if not cond:
            fails.append(name)

    tmp = tempfile.mkdtemp(prefix="wdgate-")
    state, cache = os.path.join(tmp, "s.json"), os.path.join(tmp, "c.sqlite")
    A = "https://a.wd5.myworkdayjobs.com/wday/cxs/a/Site"
    B = "https://b.wd1.myworkdayjobs.com/wday/cxs/b/Site"

    class Clock:
        def __init__(self):
            self.t, self.slept = 1_800_000_000.0, []

        def now(self):
            return self.t

        def sleep(self, s):
            self.slept.append(s)
            self.t += s

    def gate(send, clock, **kw):
        return Gate(send, state_path=state, cache_path=cache, now=clock.now,
                    sleep=clock.sleep, mono=clock.now, **kw)

    def reset():
        with contextlib.suppress(OSError):
            os.remove(state)

    # 1. The first refusal ends requests to that host for the run, and only that host.
    c, calls = Clock(), []

    def refuse_a(url, data=None):
        calls.append(url)
        return (False, 429, None) if host_of(url).startswith("a.") else (True, 200, {"k": 1})

    g = gate(refuse_a, c)
    g.request(A + "/jobs", {})
    for _ in range(50):
        g.request(A + "/job/x")
    check("a refused host receives exactly one request", sum("a.wd5" in u for u in calls) == 1)
    check("another host is still asked", g.request(B + "/jobs")[0] is True)
    # The in-run breaker, apart from the cool-down: even with the cool-down expired, the
    # SAME run must not go back. (Codex: without this case both suites passed with the
    # in-run breaker deleted, because the cool-down covered for it.)
    c.t += COOL_S[0] + 60
    n = len(calls)
    st = g.request(A + "/jobs")[1]
    check("a host refused in this run is not asked again after its cool-down ends",
          st == 429 and len(calls) == n)
    g.close()

    # 2. The cool-down outlives the run, ends on time, grows with repeats and saturates.
    reset()
    c = Clock()
    g1 = gate(refuse_a, c)
    g1.request(A + "/jobs")
    g1.close()
    g2 = gate(refuse_a, c)
    n = len(calls)
    g2.request(A + "/jobs")
    check("a later run does not ask a cooling host", len(calls) == n)
    check("the cool-down is the first step", abs(g2.cooling_until(host_of(A)) - (c.t + COOL_S[0])) < 1)
    g2.close()
    waits = []
    for _ in range(len(COOL_S) + 2):
        c.t += COOL_S[-1] + 1
        gx = gate(refuse_a, c)
        gx.request(A + "/jobs")
        waits.append(round(gx.cooling_until(host_of(A)) - c.t))
        strikes = gx.state[host_of(A)]["strikes"]
        gx.close()
    check("repeat refusals wait longer, up to the last step", waits[0] == COOL_S[1] and waits[-1] == COOL_S[-1])
    check("strikes saturate", strikes == len(COOL_S))
    g3 = gate(refuse_a, c, respect_cooldown=False)
    n = len(calls)
    g3.request(A + "/jobs")
    check("respect_cooldown=False asks anyway", len(calls) == n + 1)
    g3.mark_complete(host_of(A), A)
    check("a complete read clears strikes and cool-down, and dates only that site",
          g3.state[host_of(A)]["strikes"] == 0 and g3.state[host_of(A)]["until"] == 0
          and g3.last_ok(host_of(A), A) and not g3.last_ok(host_of(A), A + "2"))
    g3.close()

    # 3. Pacing: never two requests closer than the pace.
    c4 = Clock()
    g4 = gate(lambda u, d=None: (True, 200, {}), c4, pace=0.4)
    for _ in range(5):
        g4.request(B + "/jobs")
    check("four pauses of the full pace between five instant requests",
          len(c4.slept) == 4 and all(abs(s - 0.4) < 1e-6 for s in c4.slept))
    c4.t += 5
    n = len(c4.slept)
    g4.request(B + "/jobs")
    check("no pause when the last request was long ago", len(c4.slept) == n)

    # 4. The detail cache: a hit costs no request; an edit, age or a bad clock is a miss.
    g4.store(B + "/job/1", "Rigger", {"title": "Rigger", "canApply": True})
    hit = g4.cached(B + "/job/1", "Rigger")
    check("a stored record is returned with its age", hit and hit[0].get("canApply") is True and hit[1] == 0)
    check("an unknown url is a miss", g4.cached(B + "/job/2", "Rigger") is None)
    check("a changed listed title is a miss", g4.cached(B + "/job/1", "Senior Rigger") is None)
    check("a blank listed title still hits", g4.cached(B + "/job/1", "") is not None)
    c4.t += 2 * 86400
    check("max_age narrows the TTL", g4.cached(B + "/job/1", "Rigger", max_age=86400) is None
          and g4.cached(B + "/job/1", "Rigger") is not None)
    c4.t -= 3 * 86400
    check("a record dated in the future is a miss", g4.cached(B + "/job/1", "Rigger") is None)
    c4.t += 3 * 86400 + TTL_DAYS * 86400
    check("a record past the TTL is a miss", g4.cached(B + "/job/1", "Rigger") is None)
    g4.close()
    g5 = gate(lambda u, d=None: (True, 200, {}), c4, read_cache=False)
    g5.store(B + "/job/9", "Rigger", {"a": 1})
    check("read_cache=False (--fresh) returns nothing", g5.cached(B + "/job/9", "Rigger") is None)
    g5.close()
    g5b = gate(lambda u, d=None: (True, 200, {}), c4)
    check("but it still wrote, so the next run has the fresh record", g5b.cached(B + "/job/9", "Rigger") is not None)
    g5b.close()

    # 5. Halt: door refusals IN A ROW stop the run; any other answer at a door resets it.
    reset()
    c6, sent = Clock(), []

    def all_refused(url, data=None):
        sent.append(url)
        return False, 429, None

    hosts = [f"https://t{i}.wd5.myworkdayjobs.com/wday/cxs/t{i}/S/jobs" for i in range(HALT_AFTER + 3)]
    g6 = gate(all_refused, c6)
    for u in hosts:
        g6.request(u)
    check("the run halts after HALT_AFTER door refusals", g6.halted and len(sent) == HALT_AFTER)
    g6.close()
    for other in (200, 422):
        reset()
        seq = iter([429] * (HALT_AFTER - 1) + [other] + [429])

        def mixed(url, data=None, _seq=seq):
            st = next(_seq)
            return (st == 200), st, ({} if st == 200 else None)

        g7 = gate(mixed, c6)
        for u in hosts[:HALT_AFTER + 1]:
            g7.request(u)
        check(f"a {other} at a door breaks the run of refusals", not g7.halted)
        g7.close()

    # 6. A refusal AFTER a good answer is that host's problem, not the machine's.
    reset()
    step = {"n": 0}

    def late(url, data=None):
        step["n"] += 1
        return (True, 200, {}) if step["n"] % 2 else (False, 429, None)

    g8 = gate(late, c6)
    for u in hosts:
        g8.request(u)       # good
        g8.request(u)       # refused, mid-walk
    check("mid-walk refusals never halt the run", not g8.halted and len(g8.tripped) == len(hosts))
    g8.close()

    # 7. Two programs, one file: a save keeps what the other wrote in between.
    reset()
    ga, gb = gate(refuse_a, c6), gate(refuse_a, c6)
    ga.request(A + "/jobs")                       # A is refused, recorded by ga
    gb.mark_complete(host_of(B), B)               # gb, loaded earlier, saves B
    check("a later save does not erase another run's refusal",
          read_state(state).get(host_of(A), {}).get("until", 0) > c6.t
          and read_state(state).get(host_of(B), {}).get("sites"))
    ga.close()
    gb.close()
    # ...and a host this run saved earlier is not rewritten by a later, unrelated save.
    reset()
    g1, g2 = gate(lambda u, d=None: (True, 200, {}), c6), gate(refuse_a, c6)
    g1.mark_complete(host_of(A), A)           # g1 saves A as clean
    g2.request(A + "/jobs")                    # g2 records A refused
    g1.mark_complete(host_of(B), B)           # g1 saves B; A must keep g2's refusal
    check("an earlier save is not replayed over another client's later refusal",
          read_state(state).get(host_of(A), {}).get("until", 0) > c6.t)
    g1.close()
    g2.close()

    # 8. An unreadable cool-down file stops the run; it never opens every host.
    with open(state, "w", encoding="utf-8") as f:
        f.write("{ not json")
    try:
        gate(refuse_a, c6)
        raised = False
    except GateStateError:
        raised = True
    check("a malformed state file raises instead of opening every host", raised)
    reset()

    # 9. The lock: one sweep at a time; a dead run's lock is taken over.
    lock = os.path.join(tmp, "sweep.lock")
    with sweep_lock(lock):
        try:
            with sweep_lock(lock):
                busy = False
        except SweepBusy:
            busy = True
        check("a second sweep is refused while the first holds the lock", busy)
    check("the lock is released on exit", not os.path.exists(lock))
    with open(lock, "w") as f:
        f.write("1")
    old = time.time() - LOCK_STALE_S - 5
    os.utime(lock, (old, old))
    with sweep_lock(lock):
        check("a stale lock is taken over", True)

    print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED'}")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    if "--status" in sys.argv:
        sys.exit(_status())
    print(__doc__)
