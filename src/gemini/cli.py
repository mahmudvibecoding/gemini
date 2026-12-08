"""The gemini command: ask (one question), run (a file of them), probe (one question through each proxy)"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import uvloop

from . import runner, web


async def ask_one(prompt: str, proxy: str | None, timeout: float, max_time: float) -> str | None:
    session = web.Session(proxy, timeout, max_time=max_time)
    try:
        return await web.ask(session, prompt)
    finally:
        await session.close()


async def probe(path, at_once: int, timeout: float, max_time: float):
    """One short question through each proxy in the file, a line for each as it ends, then how many answered"""
    proxies = runner.read_proxies(path)
    limit = asyncio.Semaphore(at_once)
    answered = 0

    async def one(proxy):
        nonlocal answered
        async with limit:
            session, began = web.Session(proxy, timeout, max_time=max_time), time.monotonic()
            try:
                await session.ready()
                loaded = time.monotonic()
                answer = await web.ask(session, runner.TEST_QUESTION)
                if answer and not web.is_error_text(answer):
                    answered += 1
                line = f"page {loaded - began:.1f} s, answer {time.monotonic() - loaded:.1f} s: {answer!r}"
            except Exception as exc:  # noqa: BLE001 - a dead proxy, a refusal, a country without Gemini
                line = f"{type(exc).__name__} after {time.monotonic() - began:.1f} s: {str(exc)[:120]}"
            finally:
                await session.close()
        print(f"{proxy}  {line}", flush=True)

    await asyncio.gather(*(one(proxy) for proxy in proxies))
    print(f"Gemini answered through {answered:,} of {len(proxies):,} proxies")


def time_limits(command, defaults):
    command.add_argument(
        "--timeout",
        type=float,
        default=defaults.timeout,
        help="seconds to connect, and the longest pause in an answer (default 60)",
    )
    command.add_argument(
        "--max-time",
        type=float,
        default=defaults.max_time,
        help="seconds a request may take in all (default 90; 0: no limit)",
    )


def parser() -> argparse.ArgumentParser:
    defaults = runner.Settings()
    commands = argparse.ArgumentParser(
        prog="gemini", description="Ask Gemini's web app, signed out: one question, or a file of them"
    )
    command = commands.add_subparsers(dest="command", required=True)

    one = command.add_parser("ask", help="ask one question and print the answer")
    one.add_argument("prompt", help='the question; "-" reads it from stdin')
    one.add_argument("--proxy", help="ask through this proxy (socks5h://host:port, http://user:pass@host:port)")
    one.add_argument("--json", action="store_true", help="the answer must be JSON: print it parsed")
    time_limits(one, defaults)

    many = command.add_parser("run", help="ask every question in a file, answers appended to another file")
    many.add_argument("questions", help='a question a line, or JSON lines {"id": ..., "prompt": ...} in a .jsonl file')
    many.add_argument("answers", help='JSON lines {"id": ..., "answer": ...}; a question answered there is not asked')
    many.add_argument("--proxies", help="a file of proxies, one a line")
    many.add_argument(
        "--sessions",
        type=int,
        default=defaults.sessions,
        help="sessions from this machine's address (default 2000; 0: none)",
    )
    many.add_argument(
        "--max-proxies", type=int, help="sessions through proxies at most (default: every proxy that works)"
    )
    many.add_argument(
        "--per-session", type=int, default=defaults.per_session, help="questions in flight on a session (default 4)"
    )
    many.add_argument(
        "--in-flight", type=int, default=defaults.in_flight, help="questions in flight in all (default 40000)"
    )
    many.add_argument(
        "--processes", type=int, default=defaults.processes, help=f"worker processes (default {defaults.processes})"
    )
    time_limits(many, defaults)
    many.add_argument("--tries", type=int, default=defaults.tries, help="asks a question gets in a run (default 3)")
    many.add_argument(
        "--min-memory",
        type=float,
        default=defaults.min_memory,
        help="GB of available memory below which the run stops, on Linux (default 4)",
    )
    many.add_argument(
        "--tail",
        type=float,
        default=defaults.tail,
        help="seconds with nothing back in the run's tail before it's cut and what's left asked once more (default 30; "
        "0: wait for every answer)",
    )
    many.add_argument("--json", action="store_true", help="answers must be JSON: kept parsed, asked again when not")
    many.add_argument("--limit", type=int, help="ask only this many, for a trial")

    check = command.add_parser("probe", help="time one short question through each proxy in a file")
    check.add_argument("proxies", help="a file of proxies, one a line")
    check.add_argument("--at-once", type=int, default=100, help="proxies at a time (default 100)")
    time_limits(check, defaults)
    return commands


def need_file(path):
    if path and not Path(path).is_file():
        sys.exit(f"no such file: {path}")


def ask_command(args):
    prompt = sys.stdin.read().strip() if args.prompt == "-" else args.prompt
    try:
        answer = uvloop.run(ask_one(prompt, args.proxy, args.timeout, args.max_time))
    except (web.Refused, web.NoAnswer, web.NotOffered) as exc:
        sys.exit(f"no answer: {exc}")
    except Exception as exc:  # noqa: BLE001 - a network error or a timeout, said in one line
        sys.exit(f"no answer: {type(exc).__name__}: {exc}")
    if answer is None:
        sys.exit("no answer: no text in Gemini's answer")
    if web.is_error_text(answer):
        sys.exit(f"no answer: Gemini's error text, ask again: {answer}")
    if not args.json:
        print(answer)
        return
    try:
        print(json.dumps(web.parse_json(answer), ensure_ascii=False, indent=2))
    except ValueError:
        sys.exit(f"no JSON in the answer:\n{answer}")


def main():
    args = parser().parse_args()
    try:
        if args.command == "ask":
            ask_command(args)
        elif args.command == "run":
            need_file(args.questions)
            need_file(args.proxies)
            settings = runner.Settings(
                sessions=args.sessions,
                per_session=args.per_session,
                in_flight=args.in_flight,
                processes=args.processes,
                proxies=args.proxies,
                max_proxies=args.max_proxies,
                timeout=args.timeout,
                max_time=args.max_time,
                tries=args.tries,
                min_memory=args.min_memory,
                tail=args.tail,
                json=args.json,
                limit=args.limit,
            )
            runner.run(args.questions, args.answers, settings)
        else:
            need_file(args.proxies)
            uvloop.run(probe(args.proxies, args.at_once, args.timeout, args.max_time))
    except KeyboardInterrupt:
        sys.exit(130)
