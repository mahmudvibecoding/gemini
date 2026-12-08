"""Gemini's own web app, gemini.google.com, signed out, over plain HTTP, no browser: what asking it takes, and reading
its answers (bulk.py asks many questions at once with them). It isn't an API Google offers but the app's own,
which may change.

A session loads the app's page once (APP), for its cookies and the two values its calls carry (WIZ_global_data: cfb2h,
the build, as bl; FdrFJe as f.sid), and is used for SESSION_AGE. A question is POST .../StreamGenerate with f.req = the
question and nothing else: no "at" token, which a signed-out page hasn't, and no attestation token, which the app's
page sends over another channel; each question a new conversation. The answer streams in as it's written, in lines,
each "wrb.fr" line with the whole text so far (inner[4][0][1][0]).

The answer's text names the app's rich blocks by a placeholder address (steps, a translation card, follow-up
suggestions...): each block's content comes in the candidate's field 12, {"89": [[content, [address]], ...]}, and takes
its placeholder's place; suggestions are left out, and so is code Gemini ran for an answer (CODE_RUNS). Under a sudden
load Gemini answers some questions with its own error text instead of an answer (ERROR_TEXT). From a country where
Gemini isn't offered it answers BardErrorInfo 1060."""

import json
import re

APP = "https://gemini.google.com/app"
STREAM = "https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"
HEADERS = {"origin": "https://gemini.google.com", "referer": "https://gemini.google.com/", "x-same-domain": "1",
           "content-type": "application/x-www-form-urlencoded;charset=UTF-8"}
LANGUAGE = {"accept-language": "en-US,en;q=0.9"}
WIZ = re.compile(r"WIZ_global_data\s*=\s*(\{.*?\});</script>", re.S)
SESSION_AGE = 30 * 60  # seconds a session is used before the page is loaded again
ERROR_TEXT = re.compile(r"(?:I encountered an error doing what you asked|I seem to be encountering an error|I'm having a "
                        r"hard time fulfilling your request|(?:Sorry, )?something went wrong)", re.I)
REGION = re.compile(r'BardErrorInfo",\[(\d+),null,"([^"]*)')
PLACEHOLDER = re.compile(r"https?://googleusercontent\.com/\w+_content/[A-Za-z0-9_-]+")
SUGGESTIONS = {"59", "69"}  # blocks of follow-up suggestions (2026-11-14: "67" steps, "80" a translation card)
CODE_RUNS = re.compile(r"```\w*\?code_(?:reference|stdout)[^\n]*\n.*?```", re.S)


class Unavailable(Exception):
    """Gemini doesn't answer: its page or its answers refused, or not offered in this machine's country"""


def kind_of(node) -> str | None:
    """The first key of the first object in a block's content"""
    if isinstance(node, dict):
        return next(iter(node), None)
    if isinstance(node, list):
        for x in node:
            if (found := kind_of(x)) is not None:
                return found
    return None


def strings_of(node, out: list) -> list:
    """A block's texts in order: every string but addresses, each once in a row"""
    if isinstance(node, str):
        text = node.strip()
        if text and not text.startswith(("http://", "https://")) and (not out or out[-1] != text):
            out.append(text)
    elif isinstance(node, list):
        for x in node:
            strings_of(x, out)
    elif isinstance(node, dict):
        for x in node.values():
            strings_of(x, out)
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
    return len(text) < 400 and bool(ERROR_TEXT.match(text.strip()))
