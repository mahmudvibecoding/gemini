"""Many questions to Gemini at once, as fast as it answers (run): a file of questions in, a file of answers out, from
this machine's own address and through proxies.

A worker process for every core but two, each with its share of the questions and of the proxies: `sessions` guest
sessions from this address in all, and one through each proxy Gemini answers through, each proxy tested with a
one-word question as the work goes on; `per_session` questions in flight on a session, `in_flight` in all at most.
Under a sudden load Gemini answers some questions with its own error text, and now and then without what was asked
for: those are asked again once a worker's share is done, `tries` times in all. Answers are appended to the answers
file every 2 s, and a question answered there isn't asked again, so a stopped run (Ctrl+C) goes on from where it was.
Once the run is in its tail (all that's left is in flight or waits to be asked again, or it's the last 2%) and nothing
comes back for `tail` seconds, it's cut there (a stalled answer can take minutes) and what's left is asked once more
with fresh sessions. The proxies that worked are kept in <proxies>.worked and tested first by the next run.
"""

import asyncio
import fcntl
import json
import math
import multiprocessing as mp
import os
import random
import resource
import signal
import sys
import time
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import uvloop

from . import web

PAGE_LOADS = 20  # sessions from this address loading Gemini's page at a time, per process
TEST_AT_ONCE = 100  # proxies whose page loads at a time while they're tested, per process
STRIKES = 3  # failed asks in a row that take a proxy out
TEST_QUESTION = "Answer with one word: what is the capital of France?"
SAVE_EVERY = 2  # seconds
REPORT_EVERY = 2  # seconds
TAIL_SHARE = 0.02  # the last questions of a run that count as its tail even when they aren't in flight
# Shared counters: whether to stop, then each worker's own, each written only by that worker. counters[STOP]: 0 runs,
# 1 stops once the questions in flight end, CUT saves what's answered and ends at once (a tail cut)
STOP = 0
CUT = 2
COUNTERS = (
    "asked",
    "saved",
    "error_texts",
    "unusable",
    "failed",
    "refused",
    "given_up",
    "done",
    "timed_out",
    "proxies",
    "tested",
    "busy",
    "later",
)
ASKED, SAVED, ERROR_TEXTS, UNUSABLE, FAILED, REFUSED, GIVEN_UP, DONE, TIMED_OUT, PROXIES, TESTED, BUSY, LATER = range(
    13
)
PER_WORKER = len(COUNTERS)


@dataclass
class Settings:
    sessions: int = 2_000  # guest sessions from this machine's address, in all; 0: proxies only
    per_session: int = 4  # questions in flight on a session: at 4 under 1% of asks fail, at 32 about a third
    in_flight: int = 40_000  # questions in flight in all
    processes: int = field(default_factory=lambda: max(1, (os.cpu_count() or 4) - 2))
    proxies: str | None = None  # a file of proxy URLs, one a line
    max_proxies: int | None = None  # sessions through proxies at most; None: every proxy Gemini answers through
    timeout: float = 60  # seconds to connect, and the longest pause in an answer; asked again later past it
    max_time: float = 90  # seconds a request may take in all; 0: no limit
    tries: int = 3  # asks per question at most in a run
    min_memory: float = 4  # GB of available memory below which the run stops (Linux)
    tail: float = 30  # seconds with nothing back in the run's tail before it's cut; 0: never
    json: bool = False  # answers must be JSON: kept parsed, asked again when they aren't
    limit: int | None = None  # questions to ask at most, for a trial


def read_proxies(path) -> list[str]:
    """Proxy URLs, one a line (socks5h://host:port, http://user:pass@host:port); blank lines and # comments skipped"""
    with open(path) as lines:
        found = (line.split()[0] for line in lines if line.strip() and not line.lstrip().startswith("#"))
        return list(dict.fromkeys(found))


def worked_path(proxies) -> Path:
    """Where the proxies Gemini answered through in the last run are kept: beside the proxies file"""
    return Path(f"{proxies}.worked")


def worked_parts(proxies) -> list[Path]:
    """The files a run's workers write the proxies that worked to, one a process"""
    base = worked_path(proxies)
    return [path for path in base.parent.glob(f"{base.name}.*") if path.name[len(base.name) + 1 :].isdigit()]


def read_worked(proxies) -> set[str]:
    found = set()
    for path in [worked_path(proxies), *worked_parts(proxies)]:
        try:
            found.update(path.read_text().split())
        except OSError:
            continue
    return found


def keep_worked(proxies):
    """The proxies that worked in the last run (its workers' files) kept in <proxies>.worked"""
    parts, found = worked_parts(proxies), set()
    for path in parts:
        try:
            found.update(path.read_text().split())
        except OSError:
            continue
    if found:
        worked_path(proxies).write_text("".join(f"{proxy}\n" for proxy in sorted(found)))
    for path in parts:
        path.unlink(missing_ok=True)


def is_jsonl(path) -> bool:
    return str(path).endswith(".jsonl")


def parse_line(line: str, number: int, as_json: bool):
    """(id, prompt) of one line of the questions file"""
    if not as_json:
        return number, line.rstrip("\r\n")
    item = json.loads(line)
    prompt = item.get("prompt") if isinstance(item, dict) else None
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('each line needs a "prompt" string')
    key = item.get("id", number)
    if not isinstance(key, (str, int)) or isinstance(key, bool):
        raise ValueError('"id" must be a string or a whole number')  # noqa: TRY004 - a bad line of the file
    return key, prompt


def read_answered(path) -> set:
    """The ids answered in the answers file; a cut last line (from a killed run) is ended, so it stands alone"""
    answered = set()
    try:
        with open(path, "rb+") as lines:
            if lines.seek(0, os.SEEK_END):
                lines.seek(-1, os.SEEK_END)
                if lines.read(1) != b"\n":
                    lines.write(b"\n")
            lines.seek(0)
            for line in lines:
                try:
                    answered.add(json.loads(line)["id"])
                except (ValueError, KeyError, TypeError):
                    continue
    except FileNotFoundError:
        pass
    return answered


def scan(path, answered: set):
    """The questions file checked line by line: (how many are waiting, [(line number, id) of those answered])"""
    as_json, waiting, done = is_jsonl(path), 0, []
    with open(path, encoding="utf-8") as lines:
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                key, _ = parse_line(line, number, as_json)
            except ValueError as exc:
                sys.exit(f"{path}, line {number}: {exc}")
            if key in answered:
                done.append((number, key))
            else:
                waiting += 1
    return waiting, done


def questions_of(path, share, shares, skip):
    """A worker's share of the questions file, (id, prompt), without those in skip (answered)"""
    as_json = is_jsonl(path)
    with open(path, encoding="utf-8") as lines:
        for number, line in enumerate(lines, 1):
            if number % shares != share or not line.strip():
                continue
            key, prompt = parse_line(line, number, as_json)
            if key not in skip:
                yield key, prompt


def append_answers(path, rows):
    data = "".join(json.dumps({"id": key, "answer": answer}, ensure_ascii=False) + "\n" for key, answer in rows)
    with open(path, "a", encoding="utf-8") as out:
        fcntl.flock(out, fcntl.LOCK_EX)  # one worker's lines at a time
        out.write(data)
        out.flush()


class Proxies:
    """A worker's proxies in its rotation of sessions (start): its share of the list tested while the work goes on,
    each that Gemini answers through joining the rotation with room for per_session more questions in flight, and one
    that fails leaving it (drop). Once every proxy is tested and no session is left (no own sessions either), the run
    can't go on: dead, and the questions waiting give up."""

    def __init__(self, settings: Settings, sessions, room, counters, mine, share, shares, waiting):
        self.settings, self.sessions, self.room, self.counters, self.mine = settings, sessions, room, counters, mine
        self.share, self.shares, self.waiting = share, shares, waiting
        self.cap = math.ceil(settings.max_proxies / shares) if settings.max_proxies else None  # this process's share
        self.loads = asyncio.Semaphore(TEST_AT_ONCE)
        self.testing, self.worked, self.dead = None, None, False
        self.tasks = set()

    def start(self):
        if self.settings.proxies:
            mine = read_proxies(self.settings.proxies)
            proxies = [proxy for proxy in mine if zlib.crc32(proxy.encode()) % self.shares == self.share]
            random.shuffle(proxies)  # working ones are often next to each other in a list
            worked = read_worked(self.settings.proxies)
            proxies.sort(key=lambda proxy: proxy not in worked)  # the ones that worked last time first
            self.worked = open(f"{worked_path(self.settings.proxies)}.{os.getpid()}", "w")  # noqa: SIM115 - closed in stop
        else:
            proxies = []
        self.testing = asyncio.gather(*(self.qualify(proxy) for proxy in proxies))
        self.testing.add_done_callback(lambda _: self.check())

    def full(self) -> bool:
        return self.cap is not None and self.counters[self.mine + PROXIES] >= self.cap

    async def qualify(self, proxy):
        """The proxy into the rotation if Gemini answers through it; once there are enough, the rest aren't tested"""
        session, answer = None, None
        try:
            async with self.loads:
                if self.full() or self.counters[STOP]:
                    return
                session = web.Session(proxy, self.settings.timeout, max_time=self.settings.max_time)
                await session.ready()
            answer = await web.ask(session, TEST_QUESTION)
        except Exception:  # noqa: BLE001 - a dead proxy, a refusal, a country without Gemini: left out
            answer = None
        self.counters[self.mine + TESTED] += 1
        if answer and not web.is_error_text(answer) and not self.counters[STOP] and not self.full():
            self.worked.write(proxy + "\n")
            self.worked.flush()
            self.sessions.append(session)
            self.counters[self.mine + PROXIES] += 1
            for _ in range(self.settings.per_session):
                self.room.release()
        elif session is not None:
            await session.close()

    def check(self):
        """No session left and none to come: the questions waiting for room give up"""
        if self.testing is not None and self.testing.done() and not self.sessions and not self.dead:
            self.dead = True
            for _ in range(self.waiting):
                self.room.release()

    def background(self, coroutine):
        task = asyncio.get_running_loop().create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def drop(self, session):
        """A proxy's session out of the rotation, and its room for questions"""
        if session in self.sessions:
            self.sessions.remove(session)
            self.counters[self.mine + PROXIES] -= 1
            self.background(session.close())
            self.background(self.shrink())
            self.check()

    async def shrink(self):
        for _ in range(self.settings.per_session):
            await self.room.acquire()
            if self.dead:  # passed on to the questions giving up
                self.room.release()
                return

    async def stop(self):
        if self.testing is not None:
            self.testing.cancel()
            await asyncio.gather(self.testing, return_exceptions=True)
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.worked is not None:
            self.worked.close()


def raise_open_files():
    """As many open files as allowed: every session holds connections"""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    for wanted in (hard, 10_240):  # macOS refuses an unlimited soft limit
        if wanted == resource.RLIM_INFINITY or wanted <= soft:
            continue
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
            return
        except (ValueError, OSError):
            continue


async def work(questions, answers, settings: Settings, skip, share, shares, limit, in_flight, own, counters):
    """One worker: its share of the questions, asked and kept; its counters at counters[slot(share) + ...]"""
    raise_open_files()
    mine = slot(share)
    loads = asyncio.Semaphore(PAGE_LOADS)
    sessions = [web.Session(None, settings.timeout, loads, settings.max_time) for _ in range(own)]  # always kept
    room = asyncio.Semaphore(settings.per_session * len(sessions))  # questions in flight: per_session a session
    proxies = Proxies(settings, sessions, room, counters, mine, share, shares, in_flight)
    proxies.start()
    queue = asyncio.Queue(maxsize=in_flight * 2)
    later, pending = [], []  # asked again after the share's pass; what's to be kept
    failures = Counter()
    turn = 0

    def stopped():
        return counters[STOP] or proxies.dead

    def keep(answer):
        """(what's kept of an answer,), or None to ask the question again"""
        if not settings.json:
            return (answer,)
        try:
            return (web.parse_json(answer),)
        except ValueError:
            return None

    async def from_file():
        for taken, (key, prompt) in enumerate(questions_of(questions, share, shares, skip)):
            if stopped() or (limit is not None and taken >= limit):
                return
            await queue.put((key, prompt, 1))

    async def from_list(items):
        for item in items:
            if stopped():
                return
            await queue.put(item)

    async def asker():
        nonlocal turn
        while (item := await queue.get()) is not None:
            if stopped():  # stopping: what's queued is left for the next run, only what's in flight ends
                continue
            key, prompt, tries = item
            kept = None
            await room.acquire()
            while not sessions and not proxies.dead:  # every proxy dropped since: wait for the tests to bring more
                await asyncio.sleep(0.5)
            if not sessions:  # none left and none to come
                room.release()
                continue
            session = sessions[turn % len(sessions)]
            turn += 1
            counters[mine + BUSY] += 1
            try:
                answer = await web.ask(session, prompt)
                session.strikes = 0
                if answer is None:
                    failures["no text in the answer"] += 1
            except web.Refused:
                counters[mine + REFUSED] += 1
                answer = ""
                if session.proxy:
                    proxies.drop(session)
            except web.NotOffered:
                answer = ""
                if session.proxy:
                    proxies.drop(session)
                elif not counters[STOP]:
                    counters[STOP] = 1
                    print(
                        "stopping: Gemini isn't offered in this machine's country; ask through proxies only "
                        "(--proxies with --sessions 0)",
                        flush=True,
                    )
            except Exception as exc:  # noqa: BLE001 - asked again later
                answer = None
                if "Timeout" in type(exc).__name__:
                    counters[mine + TIMED_OUT] += 1
                    answer = ""
                else:
                    failures[str(exc) if isinstance(exc, web.NoAnswer) else type(exc).__name__] += 1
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
            elif web.is_error_text(answer):
                counters[mine + ERROR_TEXTS] += 1
            elif answer:
                kept = keep(answer)
                if kept is None:
                    counters[mine + UNUSABLE] += 1
            if kept is not None:
                pending.append((key, kept[0]))
            elif tries < settings.tries:
                later.append((key, prompt, tries + 1))
                counters[mine + LATER] = len(later)
            else:
                counters[mine + GIVEN_UP] += 1

    def save():
        rows = pending[:]
        if not rows:
            return
        append_answers(answers, rows)
        del pending[: len(rows)]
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

    async def cut_watch():
        """A tail cut: what's answered saved, and the process ends without waiting on the answers still coming"""
        while counters[STOP] != CUT:
            await asyncio.sleep(0.5)
        save()
        counters[mine + DONE] = 1
        sys.stdout.flush()
        os._exit(0)

    saving = asyncio.create_task(saver())
    watching = asyncio.create_task(cut_watch())
    feed = from_file
    try:
        while True:  # a pass over the share, then passes over what it didn't answer
            askers = [asyncio.create_task(asker()) for _ in range(in_flight)]
            await feed()
            for _ in askers:
                await queue.put(None)
            await asyncio.gather(*askers)
            if not later or stopped():
                break
            again = later[:]
            later.clear()
            counters[mine + LATER] = 0

            async def feed(again=again):
                await from_list(again)
    finally:
        watching.cancel()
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


def worker(questions, answers, settings, skip, share, shares, limit, in_flight, own, counters):
    try:  # the first process the out-of-memory killer ends, before anything else on the machine
        with open("/proc/self/oom_score_adj", "w") as adj:
            adj.write("1000")
    except OSError:
        pass
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # the main process asks the workers to stop (counters[STOP])
    uvloop.run(work(questions, answers, settings, skip, share, shares, limit, in_flight, own, counters))


def available_gb() -> float | None:
    """Available memory in GB (Linux's MemAvailable); None where it can't be read"""
    try:
        with open("/proc/meminfo") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024**2
    except OSError:
        pass
    return None


def run(questions, answers, settings: Settings):
    """Ask every question in the file questions that isn't answered in the file answers yet, keeping the answers there;
    after a tail cut, what's left is asked once more with fresh sessions"""
    sys.stdout.reconfigure(line_buffering=True)
    proxies = read_proxies(settings.proxies) if settings.proxies else []
    if not settings.sessions and not proxies:
        sys.exit("nothing to ask through: --sessions is 0 and there are no proxies")
    if one_pass(questions, answers, settings, proxies) and not settings.limit:
        print("asking what's left once more, with fresh sessions")
        one_pass(questions, answers, settings, proxies)


def one_pass(questions, answers, settings: Settings, proxies: list[str]) -> bool:
    """One run over the questions not answered yet; True when its tail was cut with questions left"""
    answered = read_answered(answers)
    waiting, done = scan(questions, answered)
    todo = min(waiting, settings.limit) if settings.limit else waiting
    if not todo:
        print(f"nothing to ask: all {len(done):,} questions are answered in {answers}")
        return False
    shares = max(1, min(settings.processes, math.ceil(todo / 200)))
    limit = math.ceil(settings.limit / shares) if settings.limit else None
    in_flight = max(1, min(settings.in_flight, todo) // shares)
    own = max(1, settings.sessions // shares) if settings.sessions else 0
    skips = [set() for _ in range(shares)]
    for number, key in done:
        skips[number % shares].add(key)
    if settings.proxies:
        keep_worked(settings.proxies)
    memory = available_gb()
    print(
        f"{todo:,} questions to ask"
        + (f" ({len(done):,} answered already)" if done else "")
        + f": {shares} processes, {own * shares:,} sessions from this address"
        + (f" and one through each of the {len(proxies):,} proxies Gemini answers through" if proxies else "")
        + (f" (at most {settings.max_proxies:,})" if proxies and settings.max_proxies else "")
        + f", up to {in_flight * shares:,} questions in flight"
        + (f"; stops below {settings.min_memory:g} GB of available memory" if memory is not None else "")
    )
    del answered, done
    context = mp.get_context("spawn")
    counters = context.Array("q", 1 + shares * PER_WORKER, lock=False)
    processes = [
        context.Process(
            target=worker,
            args=(questions, answers, settings, skips[k], k, shares, limit, in_flight, own, counters),
        )
        for k in range(shares)
    ]
    for process in processes:
        process.start()
    del skips

    def stop(signum, frame):
        if not counters[STOP]:
            counters[STOP] = 1
            print("stopping: the workers save what's answered...")

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    def totals():
        return {name: sum(counters[slot(k) + n] for k in range(shares)) for n, name in enumerate(COUNTERS)}

    started, last_saved, last_at, stopping_since = time.monotonic(), 0, time.monotonic(), None
    last_ended, last_change = 0, started  # questions answered or given up, and when that last grew
    while any(process.is_alive() for process in processes):
        time.sleep(REPORT_EVERY)
        numbers, now, memory = totals(), time.monotonic(), available_gb()
        if memory is not None and memory < settings.min_memory and not counters[STOP]:
            counters[STOP] = 1
            print(f"stopping: only {memory:.1f} GB of memory available (below {settings.min_memory:g})")
        ended = numbers["saved"] + numbers["given_up"]
        if ended != last_ended:
            last_ended, last_change = ended, now
        left = todo - ended
        if (  # the tail (all that's left is in flight or waits to be asked again, or it's the last few), and nothing
            # came back for a while
            settings.tail
            and not counters[STOP]
            and 0 < left <= max(numbers["busy"] + numbers["later"], math.ceil(todo * TAIL_SHARE))
            and now - last_change >= settings.tail
            and (ended or now - started >= 2 * settings.tail)
        ):
            counters[STOP] = CUT
            print(f"cutting the tail: {left:,} questions left with nothing back for {settings.tail:g} s")
        if counters[STOP]:
            # a cut ends the workers at once: one that doesn't end by itself is stuck
            grace = SAVE_EVERY + 3 if counters[STOP] == CUT else (settings.max_time or settings.timeout) + 15
            if stopping_since is None:
                stopping_since = now
            elif now - stopping_since > grace:
                stuck = [process for process in processes if process.is_alive()]
                for process in stuck:
                    process.kill()
                if stuck:
                    print(f"stopping: {len(stuck)} workers still busy after {grace:g} s, ended")
        minutes = (now - started) / 60
        print(
            f"{now - started:6.0f} s  {numbers['saved']:,} answers kept of {todo:,} "
            f"({(numbers['saved'] - last_saved) * 60 / (now - last_at):,.0f} a minute now, "
            f"{numbers['saved'] / minutes:,.0f} on average); in flight {numbers['busy']:,}; asked {numbers['asked']:,}; "
            f"error texts {numbers['error_texts']:,}"
            + (f", not JSON {numbers['unusable']:,}" if settings.json else "")
            + f", timed out {numbers['timed_out']:,}, failed {numbers['failed']:,}, refused {numbers['refused']:,}"
            + (f"; proxies working {numbers['proxies']:,} of {numbers['tested']:,} tested" if proxies else "")
            + (f"; memory available {memory:.0f} GB" if memory is not None else "")
            + f"; load {os.getloadavg()[0]:.0f}; workers done {numbers['done']} of {shares}"
        )
        last_saved, last_at = numbers["saved"], now
    numbers = totals()
    if settings.proxies:
        keep_worked(settings.proxies)
    failed = [process.exitcode for process in processes if process.exitcode]
    left = todo - numbers["saved"] - numbers["given_up"]
    parts = [f"{numbers['saved']:,} answers kept"]
    if numbers["given_up"]:
        parts.append(f"{numbers['given_up']:,} questions without one after {settings.tries} tries")
    if left > 0:
        parts.append(f"{left:,} left")
    if numbers["given_up"] or left > 0:
        parts[-1] += " (the next run asks them)"
    if failed:
        parts.append(f"{len(failed)} workers failed")
    cut = counters[STOP] == CUT
    state = "cut" if cut else "stopped" if counters[STOP] else "finished"
    print(f"{state} in {time.monotonic() - started:,.0f} s: " + "; ".join(parts))
    return cut and left > 0
