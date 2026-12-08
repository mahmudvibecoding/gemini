"""Gemini's own web app, gemini.google.com, signed out, over plain HTTP with a browser's TLS fingerprint: a session, a
question, and reading the answer. It isn't an API Google offers but the app's own, which may change.

A session loads the app's page once (APP) for its cookies and the two values its calls carry (WIZ_global_data: cfb2h,
the build, as bl; FdrFJe as f.sid), and is used for SESSION_AGE. A question is POST .../StreamGenerate with f.req = the
question and nothing else, each question a new conversation. The answer streams in as it is written, in lines, each
"wrb.fr" line with the whole text so far (inner[4][0][1][0]), so only the last few lines are kept (Tail).

The answer's text names the app's rich blocks by a placeholder address (steps, a translation card, follow-up
suggestions...): each block's content comes in the candidate's field 12, {"89": [[content, [address]], ...]}, and takes
its placeholder's place; suggestions are left out, and so is code Gemini ran for an answer (CODE_RUNS). Under a sudden
load Gemini answers some questions with its own error text instead of an answer (ERROR_TEXT). From a country where
Gemini isn't offered it answers BardErrorInfo 1060.
"""

import asyncio
import json
import random
import re
import time
from collections import deque

from curl_cffi import AsyncSession, CurlOpt

APP = "https://gemini.google.com/app"
STREAM = "https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"
HEADERS = {
    "origin": "https://gemini.google.com",
    "referer": "https://gemini.google.com/",
    "x-same-domain": "1",
    "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
}
LANGUAGE = {"accept-language": "en-US,en;q=0.9"}
WIZ = re.compile(r"WIZ_global_data\s*=\s*(\{.*?\});</script>", re.DOTALL)
SESSION_AGE = 30 * 60  # seconds a session is used before its page is loaded again
ERROR_TEXT = re.compile(
    r"(?:I encountered an error doing what you asked|I seem to be encountering an error"
    r"|I'm having a hard time fulfilling your request|(?:Sorry, )?something went wrong)",
    re.IGNORECASE,
)
REGION = re.compile(rb'BardErrorInfo",\[(\d+),null,"([^"]*)')
NOT_OFFERED = b"1060"  # the BardErrorInfo code of a country where Gemini isn't offered
PLACEHOLDER = re.compile(r"https?://googleusercontent\.com/\w+_content/[A-Za-z0-9_-]+")
SUGGESTIONS = {"59", "69"}  # kinds of blocks with follow-up suggestions
CODE_RUNS = re.compile(r"```\w*\?code_(?:reference|stdout)[^\n]*\n.*?```", re.DOTALL)
LINE = b'[["wrb.fr"'  # how each streamed piece of an answer starts
TAIL = 6  # streamed lines kept: an answer ends with a few lines without text
FENCED = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


class Refused(Exception):
    """Gemini refused the session: HTTP 403 or 429 on its page or on a question"""


class NoAnswer(Exception):
    """Gemini answered with another HTTP status than 200"""


class NotOffered(Exception):
    """Gemini isn't offered in the country of the address"""


def kind_of(node) -> str | None:
    """The first key of the first object in a block's content"""
    if isinstance(node, dict):
        return next(iter(node), None)
    if isinstance(node, list):
        for item in node:
            if (found := kind_of(item)) is not None:
                return found
    return None


def strings_of(node, out: list) -> list:
    """A block's texts in order: every string but addresses, each once in a row"""
    if isinstance(node, str):
        text = node.strip()
        if text and not text.startswith(("http://", "https://")) and (not out or out[-1] != text):
            out.append(text)
    elif isinstance(node, list):
        for item in node:
            strings_of(item, out)
    elif isinstance(node, dict):
        for item in node.values():
            strings_of(item, out)
    return out


def with_blocks(text: str, candidate) -> str:
    """The answer's text with each placeholder replaced by its block's text (suggestions and unknown ones dropped)"""
    blocks = {}
    try:
        entries = candidate[12][0]["89"] or []
    except (IndexError, KeyError, TypeError):
        entries = []
    for entry in entries:
        try:
            content, address = entry[0], entry[-1][0]
        except (IndexError, TypeError):
            continue
        if isinstance(address, str):
            blocks[address] = (kind_of(content), "\n".join(strings_of(content, [])))

    def put(found):
        kind, content = blocks.get(found.group(0), (None, ""))
        return "" if kind in SUGGESTIONS or not content else f"\n{content}\n"

    text = CODE_RUNS.sub("", PLACEHOLDER.sub(put, text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def text_of(line: str) -> str | None:
    """The answer so far in one of the stream's lines, None if it holds none"""
    try:
        items = json.loads(line)
    except ValueError:
        return None
    found = None
    for item in items if isinstance(items, list) else []:
        if isinstance(item, list) and len(item) > 2 and item[0] == "wrb.fr" and isinstance(item[2], str):
            try:
                candidate = json.loads(item[2])[4][0]
                if candidate[1][0]:
                    found = with_blocks(candidate[1][0], candidate)
            except (IndexError, TypeError, KeyError, ValueError):
                continue
    return found


def is_error_text(text: str) -> bool:
    """Gemini's own error text instead of an answer: the question is worth asking again"""
    return len(text) < 400 and bool(ERROR_TEXT.match(text.strip()))


def parse_json(text: str):
    """An answer asked for as JSON, parsed: as it is, from a fenced block, or from its first { or [ to its last } or ];
    ValueError when there is none"""
    try:
        return json.loads(text)
    except ValueError:
        pass
    for found in FENCED.finditer(text):
        try:
            return json.loads(found.group(1))
        except ValueError:
            continue
    starts = [at for at in (text.find("{"), text.find("[")) if at >= 0]
    if starts:
        start = min(starts)
        end = text.rfind("}" if text[start] == "{" else "]")
        if end > start:
            return json.loads(text[start : end + 1])
    raise ValueError("no JSON in the answer")


class Tail:
    """A streamed answer read as it comes, keeping only its last TAIL "wrb.fr" lines: each holds the whole text so far,
    so the body is many times the answer; region is the first BardErrorInfo code in any line"""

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
        if (
            self.region is None
            and buffer.find(b"BardErrorInfo", start, end) >= 0
            and (found := REGION.search(bytes(buffer[start:end])))
        ):
            self.region = found.group(1)
        if buffer.startswith(LINE, start, end):
            self.lines.append(bytes(buffer[start:end]))

    def text(self) -> str | None:
        """The answer's whole text: that of the last line kept that has text"""
        if self.part:  # the last line, with no line end after it
            self.line(self.part, 0, len(self.part))
            self.part = bytearray()
        for line in reversed(self.lines):
            if text := text_of(line.decode("utf-8", "replace")):
                return text
        return None


class Session:
    """One guest session, from this machine's address or through a proxy: its cookies and its page's two values, loaded
    when first used and again after SESSION_AGE or a refusal; loads, when given, limits how many sessions load their
    page at a time.

    Each request gets timeout seconds to connect and, while an answer streams in, ends after timeout seconds with less
    than a byte a second; max_time seconds is its limit in all (0: none). The library leaves a streamed answer without
    a limit in all, so one that keeps trickling in could take minutes."""

    def __init__(
        self,
        proxy: str | None = None,
        timeout: float = 60,
        loads: asyncio.Semaphore | None = None,
        max_time: float = 90,
    ):
        self.proxy, self.timeout, self.loads, self.max_time = proxy, timeout, loads, max_time
        self.http: AsyncSession | None = None
        self.values: tuple[str, str] | None = None
        self.made = 0.0
        self.strikes = 0  # failed asks in a row
        self.lock = asyncio.Lock()

    async def ready(self) -> tuple[AsyncSession, tuple[str, str]]:
        async with self.lock:
            if self.values is None or time.monotonic() - self.made > SESSION_AGE:
                if self.loads is not None:
                    async with self.loads:
                        page = await self.load()
                else:
                    page = await self.load()
                found = WIZ.search(page.text)
                if page.status_code != 200 or not found:
                    raise Refused(f"page HTTP {page.status_code}")
                data = json.loads(found.group(1))
                self.values, self.made = (data["cfb2h"], data["FdrFJe"]), time.monotonic()
        return self.http, self.values

    async def load(self):
        if self.http is not None:
            await self.http.close()
        limits = None
        if self.max_time:  # curl's own options, set after the library's: they hold for streamed answers too
            limits = {
                CurlOpt.TIMEOUT_MS: int(self.max_time * 1000),
                CurlOpt.CONNECTTIMEOUT_MS: int(self.timeout * 1000),
            }
        # No certificate checks through proxies: many free proxies fail them
        self.http = AsyncSession(
            impersonate="chrome",
            timeout=self.timeout,
            max_clients=64,
            max_redirects=5,
            proxy=self.proxy,
            verify=self.proxy is None,
            curl_options=limits,
        )
        self.values = None
        return await self.http.get(APP, headers=LANGUAGE)

    async def close(self):
        if self.http is not None:
            await self.http.close()
            self.http, self.values = None, None


async def ask(session: Session, prompt: str) -> str | None:
    """One question, a new conversation: the answer's text, or None when the answer holds none. Raises Refused when
    Gemini refuses the session, NoAnswer for another HTTP status than 200, NotOffered from a country Gemini isn't
    offered in."""
    http, (build, sid) = await session.ready()
    inner = [[prompt, 0, None, None, None, None, 0], ["en-US"], ["", "", "", None, None, None, None, None, None, ""]]
    url = f"{STREAM}?bl={build}&f.sid={sid}&hl=en-US&_reqid={random.randint(100000, 999999)}&rt=c"
    body = {"f.req": json.dumps([None, json.dumps(inner)])}
    for _ in range(2):  # now and then a session's first question gets HTTP 405: asked again as it is
        async with http.stream("POST", url, data=body, headers=HEADERS) as response:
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
            if tail.region == NOT_OFFERED:
                raise NotOffered("Gemini isn't offered in the country of this address (BardErrorInfo 1060)")
            return text
    raise NoAnswer("HTTP 405")
