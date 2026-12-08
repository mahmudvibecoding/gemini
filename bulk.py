"""Many questions to Gemini at once, as fast as it answers (run): through its own web app, signed out, over plain HTTP
(see gemini.py), through local VPN proxies (project.py lists them) and this machine's own address, with answers kept
by the Job, a stop when the machine runs low on memory (MIN_AVAILABLE_GB), and the proxies that worked in a run tested
first by the next (WORKED).

A worker process for every core but two, each with its share of the questions, loaded a page at a time, SESSIONS
guest sessions from this address in all, and its share of the VPN proxies, each tested (Gemini's page and a one-word
question) as the work goes on; each Gemini answers through becomes a session too; PER_SESSION questions in flight on
each, IN_FLIGHT in all at most. Under a sudden load Gemini answers
some questions with its own error text, and now and then without what was asked for: those are asked again once a
worker's share is done, TRIES times in all. A line every REPORT_EVERY seconds; Ctrl+C (SIGINT) or SIGTERM stops it,
saving what's answered.
"""
import asyncio
import json
import math
import multiprocessing as mp
import os
import random
import re
import signal
import sys
import time
from collections import Counter, deque
from pathlib import Path

import psycopg
import uvloop
from curl_cffi import AsyncSession

import gemini
import project as db
from project import PROXY_FILE, load_share

PROCESSES = int(os.environ.get("GEMINI_PROCESSES", max(1, (os.cpu_count() or 4) - 2)))
# Questions in flight in all. 32,000 with ~9,300 proxy sessions (and 4,000 from this address) kept 53+ GB free on the
# main server (2026-11-19); 16,000 sessions with 128,000 in flight ran it out of memory (2026-11-17)
IN_FLIGHT = int(os.environ.get("GEMINI_IN_FLIGHT", "40000"))
# Guest sessions from this machine's own address, in all: Gemini serves one address about 1,400 short answers a second
# and queues the rest (2026-11-19); GEMINI_SESSIONS=0 leaves the address out
SESSIONS = int(os.environ.get("GEMINI_SESSIONS", "2000"))
PAGE_LOADS = 20  # sessions from this address loading Gemini's page at a time, per process
WORKED = Path(__file__).resolve().parent / "worked-proxies"  # a file a process: the proxies Gemini answered through
# Questions in flight on a session: at 4, under 1% of the asks failed; at 32, a third (2026-11-15); GEMINI_PER_SESSION
PER_SESSION = int(os.environ.get("GEMINI_PER_SESSION", "4"))
QUALIFY_AT_ONCE = 100  # proxies tested at a time, per process
# Proxies' sessions in all at most: what goes through them goes through sing-box, whose memory grows with it (22 GB
# in 3 minutes at ~170K answers a minute, 2026-11-25); GEMINI_MAX_PROXIES leaves no cap when unset
MAX_PROXIES = int(os.environ.get("GEMINI_MAX_PROXIES", "0")) or None
STRIKES = 3  # failed asks in a row that take a proxy out
TEST_QUESTION = "Answer with one word: what is the capital of France?"
ANSWER_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "60"))  # seconds; asked again later past it
STOP_GRACE = ANSWER_TIMEOUT + 15  # seconds a stopping run waits for its workers; then the rest are ended
TRIES = 3  # asks per question at most in a run
PAGE = 1_000  # questions a worker loads at a time
SAVE_EVERY = 2  # seconds
REPORT_EVERY = 2  # seconds
# Below this much available memory the run stops, saving what's answered: other jobs (PostgreSQL, GPU work) may share
# the machine, and running it out of memory kills them
MIN_AVAILABLE_GB = float(os.environ.get("GEMINI_MIN_AVAILABLE_GB", "10"))
MARK = b'\n[["wrb.fr"'  # where each streamed piece of an answer starts
# Shared counters: whether to stop (set by the main process), then each worker's own, each written only by that worker
STOP = 0
ASKED, SAVED, ERROR_TEXTS, UNUSABLE, FAILED, REFUSED, GIVEN_UP, DONE, TIMED_OUT, PROXIES, TESTED, BUSY = range(12)
COUNTERS = ("asked", "saved", "error_texts", "unusable", "failed", "refused", "given_up", "done", "timed_out",
            "proxies", "tested", "busy")
PER_WORKER = len(COUNTERS)


class Job:
    """What a run asks Gemini and keeps. A subclass, in a module the worker processes can import (each starts afresh),
    gives what's below; its instance goes to each worker as it is (after count, in the main process)."""
    saved_name = "answers"

    def count(self, conn):
        """How many questions there are to ask now (conn: a psycopg connection); the place for anything to do first"""
        raise NotImplementedError

    async def load(self, conn, share, shares, after, page):
        """A worker's next page of its share of the questions: [(order, key, question)], in order, after the one
        ordered after (None at first); [] when there are no more"""
        raise NotImplementedError

    def keep(self, answer):
        """What's kept of an answer, a tuple, or None to ask the question again"""
        return (answer,)

    def prepare(self):
        """Once in each worker, before its first save"""

    def save(self, rows):
        """Keep rows, [(key, *what keep gave)]"""
        raise NotImplementedError

    def for_worker(self, share, shares):
        """What goes to the worker of share of shares (in the main process): itself, or a lighter copy with only what
        that worker needs"""
        return self


class Refused(Exception):
    """Gemini refused this session: its page or an answer, HTTP 403 or 429"""


class NoAnswer(Exception):
    """Gemini answered with another HTTP status than 200"""


class Session:
    """One guest session, from this machine's address or through a proxy: its cookies and its page's two values,
    loaded when first used and again after gemini.SESSION_AGE or a refusal"""

    def __init__(self, loads, proxy=None):
        self.http, self.values, self.made, self.loads, self.proxy = None, None, 0.0, loads, proxy
        self.strikes = 0  # failed asks in a row
        self.lock = asyncio.Lock()

    async def ready(self):
        async with self.lock:
            if self.values is None or time.monotonic() - self.made > gemini.SESSION_AGE:
                async with self.loads:
                    if self.http is not None:
                        await self.http.close()
                    # verify=False through the proxies: no certificate checks there (all the data is public)
                    self.http, self.values = AsyncSession(impersonate="chrome", timeout=ANSWER_TIMEOUT,
                                                          max_clients=64, max_redirects=5, proxy=self.proxy,
                                                          verify=self.proxy is None), None
                    page = await self.http.get(gemini.APP, headers=gemini.LANGUAGE)
                found = gemini.WIZ.search(page.text)
                if page.status_code != 200 or not found:
                    raise Refused(f"page HTTP {page.status_code}")
                data = json.loads(found.group(1))
                self.values, self.made = (data["cfb2h"], data["FdrFJe"]), time.monotonic()
        return self.http, self.values

    async def close(self):
        if self.http is not None:
            await self.http.close()


TAIL = 6  # a streamed answer's last "wrb.fr" lines kept (the last with text is the answer)
LINE = MARK[1:]  # how a streamed piece's line starts
REGION = re.compile(gemini.REGION.pattern.encode())


class Tail:
    """A streamed answer read as it comes: only its last TAIL "wrb.fr" lines are kept, as each holds the whole text so
    far and the body is the text over and over (a posts answer of 2.5 KB of text in 300 KB on average, up to 750 KB);
    region is the first BardErrorInfo code in any line"""

    def __init__(self):
        self.lines, self.part, self.region = deque(maxlen=TAIL), bytearray(), None

    def feed(self, chunk: bytes):
        part = self.part
        part += chunk
        start = 0
        while (end := part.find(b"\n", start)) >= 0:
            self.line(part, start, end)
            start = end + 1
        if start:
            del part[:start]

    def line(self, buffer, start, end):
        if self.region is None and buffer.find(b"BardErrorInfo", start, end) >= 0:
            if found := REGION.search(bytes(buffer[start:end])):
                self.region = found.group(1)
        if buffer.startswith(LINE, start, end):
            self.lines.append(bytes(buffer[start:end]))

    def text(self) -> str | None:
        """The answer's whole text: that of the last line kept that has text"""
        if self.part:  # the last line, with no line end after it
            self.line(self.part, 0, len(self.part))
            self.part = bytearray()
        for line in reversed(self.lines):
            if text := gemini.text_of(line.decode("utf-8", "replace")):
                return text
        return None


def last_text(body: bytes) -> str | None:
    """The answer's whole text: the last streamed piece with text, found from the end, only it parsed"""
    end = len(body)
    while (at := body.rfind(MARK, 0, end)) >= 0:
        stop = body.find(b"\n", at + 1)
        text = gemini.text_of(body[at + 1:stop if stop > 0 else len(body)].decode("utf-8", "replace"))
        if text:
            return text
        end = at
    return None


async def ask(session: Session, text: str) -> str | None:
    """One question: the answer's text, or None when it holds none; Refused when Gemini refuses the session, NoAnswer
    for another status than 200"""
    http, (build, sid) = await session.ready()
    inner = [[text, 0, None, None, None, None, 0], ["en-US"], ["", "", "", None, None, None, None, None, None, ""]]
    url = f"{gemini.STREAM}?bl={build}&f.sid={sid}&hl=en-US&_reqid={random.randint(100000, 999999)}&rt=c"
    body = {"f.req": json.dumps([None, json.dumps(inner)])}
    for _ in range(2):  # now and then a session's first question gets 405: asked again as is
        async with http.stream("POST", url, data=body, headers=gemini.HEADERS) as response:
            if response.status_code == 405:
                continue
            if response.status_code in (403, 429):
                session.values = None
                raise Refused(f"HTTP {response.status_code}")
            if response.status_code != 200:
                raise NoAnswer(f"HTTP {response.status_code}")
            tail = Tail()
            async for chunk in response.aiter_content():
                tail.feed(chunk)
            text = tail.text()
            if tail.region == b"1060":
                raise gemini.Unavailable("Gemini isn't offered in this proxy's country (BardErrorInfo 1060)")
            return text
    raise NoAnswer("HTTP 405")


class Proxies:
    """A worker's VPN proxies in its rotation of sessions (start): its share of the list tested, QUALIFY_AT_ONCE at a
    time while the work goes on, each that Gemini answers through joining the rotation with room for PER_SESSION more
    questions in flight, and one that fails leaving it (drop)."""

    def __init__(self, sessions, room, counters, mine, share, shares):
        self.sessions, self.room, self.counters, self.mine = sessions, room, counters, mine
        self.share, self.shares = share, shares
        self.cap = math.ceil(MAX_PROXIES / shares) if MAX_PROXIES else None  # this process's share of the cap
        self.loads = asyncio.Semaphore(QUALIFY_AT_ONCE)
        self.testing = None

    def start(self):
        proxies = load_share(PROXY_FILE, self.share, self.shares)
        random.shuffle(proxies)  # the working ones are spread over the list
        worked = set()
        for path in WORKED.glob("*.txt") if WORKED.exists() else []:
            worked.update(path.read_text().split())
        proxies.sort(key=lambda proxy: proxy not in worked)  # the ones that worked last time first
        WORKED.mkdir(exist_ok=True)
        self.worked = open(WORKED / f"{os.getpid()}.txt", "w")
        self.testing = asyncio.gather(*(self.qualify(proxy) for proxy in proxies))

    async def qualify(self, proxy):
        """The proxy into the rotation if Gemini answers through it"""
        if self.cap is not None and self.counters[self.mine + PROXIES] >= self.cap:
            return  # enough of them: the rest aren't tested
        session, answer = Session(self.loads, proxy), None
        try:
            answer = await ask(session, TEST_QUESTION)
        except Exception:  # noqa: BLE001 - a dead proxy, a refusal, a country without Gemini: left out
            answer = None
        self.counters[self.mine + TESTED] += 1
        full = self.cap is not None and self.counters[self.mine + PROXIES] >= self.cap
        if answer and not gemini.is_error_text(answer) and not self.counters[STOP] and not full:
            self.worked.write(proxy + "\n")
            self.worked.flush()
            self.sessions.append(session)
            self.counters[self.mine + PROXIES] += 1
            for _ in range(PER_SESSION):
                self.room.release()
        else:
            await session.close()

    def drop(self, session):
        """A proxy's session out of the rotation, and its room for questions"""
        if session in self.sessions:
            self.sessions.remove(session)
            self.counters[self.mine + PROXIES] -= 1
            loop = asyncio.get_running_loop()
            loop.create_task(session.close())
            loop.create_task(self.shrink())

    async def shrink(self):
        for _ in range(PER_SESSION):
            await self.room.acquire()

    async def stop(self):
        if self.testing is not None:
            self.testing.cancel()
            await asyncio.gather(self.testing, return_exceptions=True)


async def work(job, share, shares, limit, in_flight, own, counters):
    """One worker: its share of the questions, asked and kept; its counters at counters[slot(share) + ...]"""
    import resource
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    mine = slot(share)
    loads = asyncio.Semaphore(PAGE_LOADS)
    sessions = [Session(loads) for _ in range(own)]  # this machine's address: always kept
    room = asyncio.Semaphore(PER_SESSION * len(sessions))  # questions in flight: PER_SESSION a session at most
    proxies = Proxies(sessions, room, counters, mine, share, shares)
    proxies.start()
    queue = asyncio.Queue(maxsize=in_flight * 2)
    later, pending = [], []  # asked again after the share's pass; what's to be kept
    failures = Counter()
    turn = 0
    job.prepare()
    async with await db.connect() as conn:

        async def from_job():
            taken, after = 0, None
            while not counters[STOP] and (limit is None or taken < limit):
                rows = await job.load(conn, share, shares, after, PAGE)
                if not rows:
                    break
                for _, key, text in rows:
                    await queue.put((key, text, 1))
                    taken += 1
                    if limit is not None and taken >= limit:
                        break
                after = rows[-1][0]

        async def from_list(items):
            for item in items:
                if counters[STOP]:
                    return
                await queue.put(item)

        async def asker():
            nonlocal turn
            while (item := await queue.get()) is not None:
                if counters[STOP]:  # stopping: what's queued is left for the next run, only what's in flight ends
                    continue
                key, text, tries = item
                kept = None
                await room.acquire()
                while not sessions:  # every proxy dropped since: wait for the tests to bring more
                    await asyncio.sleep(0.5)
                session = sessions[turn % len(sessions)]
                turn += 1
                counters[mine + BUSY] += 1
                try:
                    answer = await ask(session, text)
                    session.strikes = 0
                    if answer is None:
                        failures["no text in the answer"] += 1
                except Refused:
                    counters[mine + REFUSED] += 1
                    answer = ""
                    if session.proxy:
                        proxies.drop(session)
                except gemini.Unavailable:
                    if not session.proxy:
                        raise
                    proxies.drop(session)
                    answer = ""
                except Exception as exc:  # noqa: BLE001 - asked again later
                    answer = None
                    if "Timeout" in type(exc).__name__:
                        counters[mine + TIMED_OUT] += 1
                        answer = ""
                    else:
                        failures[str(exc) if isinstance(exc, NoAnswer) else type(exc).__name__] += 1
                    if session.proxy:
                        session.strikes += 1
                        if session.strikes >= STRIKES:
                            proxies.drop(session)
                finally:
                    room.release()
                    counters[mine + BUSY] -= 1
                counters[mine + ASKED] += 1
                if answer is None:
                    counters[mine + FAILED] += 1
                elif gemini.is_error_text(answer):
                    counters[mine + ERROR_TEXTS] += 1
                elif answer and (kept := job.keep(answer)) is None:
                    counters[mine + UNUSABLE] += 1
                if kept is not None:
                    pending.append((key, *kept))
                elif tries < TRIES:
                    later.append((key, text, tries + 1))
                else:
                    counters[mine + GIVEN_UP] += 1

        def save():
            rows = pending[:]
            if not rows:
                return
            job.save(rows)
            del pending[:len(rows)]
            counters[mine + SAVED] += len(rows)

        ending = asyncio.Event()

        async def saver():
            while True:
                try:
                    await asyncio.wait_for(ending.wait(), timeout=SAVE_EVERY)
                except TimeoutError:
                    pass
                last = ending.is_set()
                save()
                if last:
                    return

        saving = asyncio.create_task(saver())
        feed = from_job
        try:
            while True:  # a pass over the share, then passes over what it didn't answer
                askers = [asyncio.create_task(asker()) for _ in range(in_flight)]
                await feed()
                for _ in askers:
                    await queue.put(None)
                await asyncio.gather(*askers)
                if not later or counters[STOP]:
                    break
                again = later[:]
                later.clear()

                async def feed(again=again):
                    await from_list(again)
        finally:
            await proxies.stop()
            ending.set()
            await saving
            for session in sessions:
                await session.close()
    if failures:
        print(f"  worker {share}: failed asks by kind: {dict(failures.most_common(5))}", flush=True)
    counters[mine + DONE] = 1


def slot(share):
    return 1 + share * PER_WORKER


def worker(job, share, shares, limit, in_flight, own, counters):
    # The first process the out-of-memory killer ends, never PostgreSQL: a crash recovery empties every unlogged table
    try:
        with open("/proc/self/oom_score_adj", "w") as adj:
            adj.write("1000")
    except OSError:
        pass
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # the main process asks the workers to stop (counters[STOP])
    uvloop.run(work(job, share, shares, limit, in_flight, own, counters))


def available_gb():
    with open("/proc/meminfo") as meminfo:
        for line in meminfo:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 2**20
    return float("inf")


def run(job, argument=None):
    """Ask Gemini job's questions (a Job) and keep the answers: all of them, or, with a number as argument, that many
    for a trial"""
    sys.stdout.reconfigure(line_buffering=True)
    if argument is not None and not str(argument).isdigit():
        sys.exit(f"the argument is how many questions to ask, for a trial, not {argument!r}")
    with psycopg.connect(db.url(), autocommit=True) as conn:
        waiting = job.count(conn)
    todo = min(waiting, int(argument)) if argument else waiting
    if not todo:
        print("no questions to ask Gemini")
        return
    shares = max(1, min(PROCESSES, math.ceil(todo / 200)))
    limit = math.ceil(int(argument) / shares) if argument else None
    in_flight = max(1, min(IN_FLIGHT, todo) // shares)
    own = SESSIONS // shares if SESSIONS else 0  # a small run needs as many
    print(f"{waiting:,} questions to ask Gemini{f', {todo:,} of them for this trial' if argument else ''}: {shares} "
          f"processes, {own * shares:,} Gemini sessions from this address and one through each VPN proxy Gemini "
          f"answers through, up to {in_flight * shares:,} questions in flight; stops below {MIN_AVAILABLE_GB:g} GB of "
          f"available memory")
    context = mp.get_context("spawn")
    counters = context.Array("q", 1 + shares * PER_WORKER, lock=False)
    processes = [context.Process(target=worker, args=(job.for_worker(k, shares), k, shares, limit, in_flight, own,
                                                          counters))
                 for k in range(shares)]
    for process in processes:
        process.start()

    def stop(signum, frame):
        counters[STOP] = 1
        print("stopping: the workers save what's answered...")

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    def totals():
        return {name: sum(counters[slot(k) + n] for k in range(shares)) for n, name in enumerate(COUNTERS)}

    started, last_saved, last_at = time.monotonic(), 0, time.monotonic()
    stopping_since = None
    while any(p.is_alive() for p in processes):
        time.sleep(REPORT_EVERY)
        numbers, now = totals(), time.monotonic()
        memory = available_gb()
        if memory < MIN_AVAILABLE_GB and not counters[STOP]:
            counters[STOP] = 1
            print(f"stopping: only {memory:.1f} GB of memory available (below {MIN_AVAILABLE_GB:g})")
        if counters[STOP]:
            if stopping_since is None:
                stopping_since = now
            elif now - stopping_since > STOP_GRACE:
                left = [p for p in processes if p.is_alive()]
                for p in left:
                    p.kill()
                if left:
                    print(f"stopping: {len(left)} workers still waiting on stalled answers after {STOP_GRACE} s, "
                          f"ended (what they had answered is saved)")
        minutes = (now - started) / 60
        print(f"{now - started:6.0f} s  {numbers['saved']:,} {job.saved_name} kept of {todo:,} "
              f"({(numbers['saved'] - last_saved) * 60 / (now - last_at):,.0f} a minute now, "
              f"{numbers['saved'] / minutes:,.0f} on average); in flight {numbers['busy']:,}; asked "
              f"{numbers['asked']:,}; error texts {numbers['error_texts']:,}, not JSON {numbers['unusable']:,}, "
              f"timed out {numbers['timed_out']:,}, failed {numbers['failed']:,}, refused {numbers['refused']:,}; "
              f"proxies working {numbers['proxies']:,} of {numbers['tested']:,} tested; memory available "
              f"{memory:.0f} GB, load {os.getloadavg()[0]:.0f}; workers done {numbers['done']} of {shares}")
        last_saved, last_at = numbers["saved"], now
    numbers = totals()
    failed = [p.exitcode for p in processes if p.exitcode]
    print(f"{'stopped' if counters[STOP] else 'finished'} in {time.monotonic() - started:,.0f} s: "
          f"{numbers['saved']:,} {job.saved_name} kept; {numbers['given_up']:,} questions without one after {TRIES} "
          f"tries (asked by the next run)" + (f"; {len(failed)} workers failed" if failed else ""))
