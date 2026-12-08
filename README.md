# gemini

Asks Gemini's web app (gemini.google.com) signed out, over plain HTTP with a browser's TLS fingerprint: one question,
or a file of them, many at once from this machine's address and through proxies. It uses the app's own interface, not
an API Google offers, so it can change without notice.

Needs Linux or macOS, Python 3.11+ and [uv](https://docs.astral.sh/uv/). uv downloads a suitable Python by itself when
the machine has none.

## Install

uv, if it isn't installed yet (into `~/.local/bin`, no sudo; `brew install uv` also works on macOS):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source $HOME/.local/bin/env   # uv on the PATH in this shell; new shells have it already
```

The runner:

```bash
git clone https://github.com/mahmudvibecoding/gemini.git
cd gemini
uv sync
```

Without uv: `pip install .` in a virtual environment, then the same commands without `uv run`.

## One question

```bash
uv run gemini ask "What is the capital of France?"
uv run gemini ask --json "List three primary colours as a JSON array"
uv run gemini ask --proxy socks5h://127.0.0.1:1080 "What is the capital of France?"
cat prompt.txt | uv run gemini ask -
```

## A file of questions

```bash
uv run gemini run questions.txt answers.jsonl
```

- `questions.txt`: a question a line; its id is the line's number.
- `questions.jsonl`: JSON lines, `{"id": "q1", "prompt": "..."}`; without `id`, the line's number.
- `answers.jsonl`: JSON lines, `{"id": "q1", "answer": "..."}`, appended every 2 s. A question answered there isn't
  asked again: Ctrl+C stops a run, and the same command goes on from where it stopped.

A line every 2 s shows the answers kept, how fast, the questions in flight, Gemini's error texts, timeouts and refusals.
Each request gets 60 s to connect, ends if its answer stalls for 60 s (`--timeout`), and takes 90 s at most
(`--max-time`). A question without an answer is asked again at the end, up to `--tries` times. Once the run is in its
tail (all that's left is in flight or waits to be asked again, or it's the last 2%) and nothing comes back for 30 s
(`--tail`), it's cut there and what's left is asked once more with fresh sessions; anything still left is asked by the
next run.

Answers that must be JSON, kept parsed (an answer that doesn't parse is asked again):

```bash
uv run gemini run questions.jsonl answers.jsonl --json
```

A short trial first:

```bash
uv run gemini run questions.jsonl answers.jsonl --limit 100
```

## Proxies

A proxy URL a line: `socks5h://host:port`, `socks5://user:pass@host:port`, `http://host:port`.

```bash
uv run gemini run questions.jsonl answers.jsonl --proxies proxies.txt
uv run gemini run questions.jsonl answers.jsonl --proxies proxies.txt --sessions 0   # proxies only
uv run gemini probe proxies.txt   # one short question through each proxy, timed
```

Each proxy is tested with a one-word question while the run goes on, and the ones Gemini answers through join it. The
ones that worked are kept in `proxies.txt.worked` and tested first by the next run.

## Options of `run`

| Option | Default | What it sets |
|---|---|---|
| `--sessions` | 2000 | sessions from this machine's address; 0: proxies only |
| `--proxies` | none | a file of proxies |
| `--max-proxies` | every one that works | sessions through proxies at most |
| `--per-session` | 4 | questions in flight on a session |
| `--in-flight` | 40000 | questions in flight in all |
| `--processes` | cores − 2 | worker processes |
| `--timeout` | 60 | seconds to connect, and the longest pause in an answer |
| `--max-time` | 90 | seconds a request may take in all; 0: no limit |
| `--tries` | 3 | asks a question gets in a run |
| `--min-memory` | 4 | GB of available memory below which the run stops (Linux) |
| `--tail` | 30 | seconds with nothing back in the run's tail before it's cut; 0: never cut |
| `--json` | off | answers must be JSON |
| `--limit` | all | ask only this many |

Gemini serves one address about 1,400 short answers a second and queues the rest: past that, more speed comes from
proxies.
