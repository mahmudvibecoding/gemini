# gemini

Asks Gemini's own web app (gemini.google.com) many questions at once: signed out, over plain HTTP with a Chrome TLS
fingerprint (curl_cffi), from this machine's address and through local proxies. It uses the app's internal interface,
not an API Google offers, so it can change without notice.

| File | What it does |
|---|---|
| `gemini.py` | The app's page and request, and reading a streamed answer (rich blocks, Gemini's error texts) |
| `bulk.py` | The runner: worker processes, sessions, proxy tests, retries, a stop on low memory, a progress line every 2 s |
| `project.py` | The database URL, and the list of local proxies (every `127.1.x.1` port sing-box listens on) |
| `probe.py` | Times one short question through each proxy given on stdin |

## Running

Linux (it reads `/proc` and runs `ss`), PostgreSQL, and Python with `curl_cffi`, `uvloop` and `psycopg`.

A job is a subclass of `bulk.Job` in a module the worker processes can import (see `Job` in bulk.py): `count`, `load`
(a worker's next page of questions), `save`, and `keep`, which can return `None` to ask again (an answer that isn't
JSON, say).

```python
# capitals.py
import json

import bulk

COUNTRIES = ["France", "Japan", "Peru"]


class Capitals(bulk.Job):
    def count(self, conn):
        return len(COUNTRIES)

    async def load(self, conn, share, shares, after, page):
        rows = [(n, country, f"Answer with one word: what is the capital of {country}?")
                for n, country in enumerate(COUNTRIES) if (after is None or n > after) and n % shares == share]
        return rows[:page]

    def save(self, rows):
        with open("answers.jsonl", "a") as out:
            out.writelines(json.dumps({"key": key, "answer": answer}) + "\n" for key, answer in rows)
```

```python
# run_capitals.py
import sys

import bulk
import capitals

if __name__ == "__main__":  # the worker processes import this file too
    bulk.run(capitals.Capitals(), sys.argv[1] if len(sys.argv) > 1 else None)
```

```bash
python project.py          # lists the local proxies in vpn_proxies.txt (none: this machine's address only)
python -u run_capitals.py  # every question; a number asks only that many, for a trial
```

Settings, from the environment:

| Variable | Default | What it sets |
|---|---|---|
| `DATABASE_URL` | `host=/var/run/postgresql` | the database (the run connects even if the job doesn't read it) |
| `GEMINI_SESSIONS` | 2,000 | sessions from this machine's address; 0 leaves it out |
| `GEMINI_MAX_PROXIES` | no cap | sessions through proxies |
| `GEMINI_PER_SESSION` | 4 | questions in flight on a session |
| `GEMINI_IN_FLIGHT` | 40,000 | questions in flight in all |
| `GEMINI_PROCESSES` | cores − 2 | worker processes |
| `GEMINI_TIMEOUT` | 60 | seconds an answer may take |
| `GEMINI_MIN_AVAILABLE_GB` | 10 | available memory below which the run stops |
