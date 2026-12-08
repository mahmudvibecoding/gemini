# What we learned running Gemini (for AI agents)

Read this before you run anything with this runner. It's everything the team learned asking Gemini's web app millions
of questions on the A40 server: settings, limits, prompts, and the mistakes not to repeat. The commands are in
README.md.

## What this is, and what it isn't

- It asks Gemini's own web app, signed out, over plain HTTP with a browser's TLS fingerprint. It costs nothing but
  time. Use it for offline bulk work (labelling, extraction, judgments), never for anything a person waits on: answers
  take 5–90 s, and the route can stop working any day.
- It's the app's internal interface, not an API Google offers. The app's page also sends an attestation token over
  another channel; the plain request still gets answers without it (checked 2026-12-08). If Google starts refusing
  it, stop and tell the team. Never fake attestation tokens, solve captchas or sign in with accounts to get around a
  block.
- Don't switch to official or paid Gemini APIs on your own: this route is the team's choice.
- It's free, so don't trim requests to save effort: more and better-shaped questions beat fewer.

## Before every big run

1. **Check quality first, on ~100 real questions, never 3.** A 3-question test once had us call a working route dead.
   Run `--limit 100` into a scratch answers file, read the answers yourself, count the failures by kind. A prompt
   that fails on quality never gets a speed run.
2. **Sample from big, busy sources** (news-like, large audience), a few items from each. Random rows are mostly small
   and spam.
3. **Size the job to its purpose.** A test set is a sample, never whole months. Say the size and the expected hours
   before you start.
4. **Make a fresh proxy list right before the run** (see Proxies). Free VPN configs die within about an hour.
5. **Look at the machine:** `free -g`, `uptime`, and what else runs
   (`ps -eo user,pid,rss,etime,args --sort=-rss | head`). Never run two big Gemini runs at once.
6. **Make sure no copy is already running.** A command that was rejected, interrupted or timed out may still be
   running: check `ps` and its log before starting again, and start long runs under `flock`.
7. **Use neutral names.** Other users can read shared folders: folders, files, logs and comments must not say what the
   work is about. `chmod 700` every new folder.

## The A40 server

52 cores, 110 GB of RAM plus 159 GB of swap, one 4 TB spinning disk, an NVIDIA A40. It's shared: PostgreSQL (16 GB
of shared buffers), the team's services and collectors (load 30–280; one collector alone has taken ~35 GB), a proxy
service with ~130K local proxies, and teammates' GPU jobs. This runner doesn't use the GPU.

- Keep at least 4 GB of memory available: `--min-memory` (4 by default) stops the run below it. The stop isn't
  instant (memory fell another 3–4 GB while workers finished), so leave a margin when others are busy.
- Ramp up in steps and watch `free -g` and the load: stop at the first sign of swapping or a load above ~52.
- Never more than ~4,000 own sessions or ~32,000 questions in flight without measuring memory first. 16,000 sessions
  with 128,000 in flight ran the machine out of memory within a minute; the kernel killed PostgreSQL and a teammate's
  GPU job.
- The runner's workers ask the kernel to kill them first when memory runs out (`oom_score_adj` 1000).
- Don't stop, restart or pause other people's services or containers: ask their owner. Commands with sudo are for
  people, not agents.

## Settings that worked on the A40

| Job | `--sessions` | `--max-proxies` | `--in-flight` | Speed |
|---|---|---|---|---|
| Short questions (one word, small JSON) | 1,200 | 3,000 | 32,000 | 150–200K answers/min in the first minutes |
| Medium prompts (2–12 KB: posts, batches) | 4,000 | 4,000 | 16,000–32,000 | 80–156K/min |
| Long prompts (transcripts up to ~64K characters) | 4,000 | 4,000 | 16,000 | 60–76K/min |
| Own address only, short prompts | 4,000 | – | 16,000 | 100–110K/min |
| Own address only, 6–10K-character prompts | 4,000 | – | 16,000 | 30–50K/min, a fifth of answers over 45 s |

- Keep `--per-session` at 4: at 32 a session, a third of the asks failed.
- `--processes` defaults to cores − 2 (50 here).
- Set `MALLOC_ARENA_MAX=2` for long runs: it keeps the workers' memory down.
- Workers held 28–36 GB at 16–32K in flight with medium prompts. Long transcripts at 32K in flight took them to 45 GB,
  hence 16K.

## Speed limits you'll hit

- **One address:** Gemini serves about 1,400 short answers a second to one address and queues the rest. Answers slowed
  from ~17 s to ~30 s as in-flight grew. More speed comes from proxies, not from more sessions.
- **503 storms:** with short prompts, 4,000 own sessions drew HTTP 503 by the hundred thousand after 4–5 minutes. When
  the rate falls under half its best, stop the run and start it again: fresh sessions are fast again, and answered
  questions are skipped. Long prompts were fine at 4,000.
- **Working proxies are the ceiling:** 127K answers/min at 24K in flight through ~5,700 working proxies, with the CPU
  at ~40%. JSON answers from the own address and proxies together reached 337K/min.
- **It varies by day:** on a bad day the server's own address got mostly error texts while proxies still worked.
- **Run bulk jobs on the server.** From an office laptop answers were slower (20–80 s) and less reliable.

## Proxies on the A40

The team's proxy service keeps ~130K local SOCKS proxies on 127.1.x.1 ports (sing-box running public VPN configs).
Make the list right before each run:

```bash
ss -ltnH | awk '{print $4}' | grep '^127\.1\.' | sed 's#^#socks5h://#' > proxies.txt
wc -l proxies.txt   # 0: the service is off, ask its owner
```

- About 10% of them load Gemini's page and ~7% answer. A third of those that load are in countries where Gemini isn't
  offered (BardErrorInfo 1060). On 2026-12-08: 400 tested, 40 loaded the page, 27 answered, 12 not offered.
- Dead proxies fail in under a second; ~3% hang until the 60 s connect timeout.
- The service refreshes its lists every 30 minutes and restarts the sing-box groups that changed, which kills the
  sessions through them (once 3,966 working proxies fell to 298 in a minute). The runner drops failing proxies and
  keeps testing more, so expect dips in long runs. Don't pause or restart the service yourself.
- sing-box's memory grows with traffic (15–22 GB, more after a day of heavy use): cap the proxies with
  `--max-proxies`.
- `proxies.txt.worked` makes the next run test the proxies that worked first; it goes stale after a refresh.
- Certificates aren't checked through proxies: many free VPNs fail the check, and the data is public anyway.
- Plain public (non-VPN) proxies aren't worth it: ~0.2% work, and they're slow.

## Writing prompts

- **Ask for JSON only, in the exact shape**, and run with `--json`: answers that don't parse are asked again.
- **Batch small items, numbered:** up to ~20 items or ~8,000 characters a question (posts in windows of 12,000 bytes,
  chat messages 5,000, comments 100 or 5,000 characters, single words 100 a question). Map the answers back by number
  and check that every number came back. Long answers get cut off and their JSON breaks: ask those again in smaller
  windows.
- **Long texts:** Gemini skims. A 15K-character transcript in one question was fine; a 62K one answered in ~20 s but
  missed things a 4-piece run found. Split long texts into ~15K pieces and ask a merge question; key the pieces
  `<id>#k/n` so reruns skip the answered ones.
- **"List every one of them, however many there are."** Without it, lists stop early.
- **Say what to leave out in its own paragraph, after the list of what to include.** A sentence inside the list was
  ignored: it kept 10 countries it had been told to drop.
- **Ask for one fixed spelling and script for names**, or the same thing comes back in many forms across answers.
- **Give context.** A title and description beside a transcript fixed names and kept misheard forms as spellings. But
  footers ("Instagram | Facebook | X", lists of links) bring in noise, and Gemini rewrites links as markdown.
- **Ask for a one-sentence description of each item you extract.** They came back mostly right and helped later
  merging.
- Answers come in the question's language (49 of 50).
- **Judgments (same or different, keep or drop):** one item a question, against all its nearest neighbours, with their
  names, descriptions and spellings. Ask from both sides and act only on mutual answers. Precision first: a wrong
  merge is worse than a missed one.
- **No string or regex rules for decisions that need context:** a word list can't read it ("FB" is Facebook or
  Fenerbahçe). Ask Gemini with the context instead.
- **Give it enough real content.** Judgments from thin samples (a few short messages) were wrong; the re-judge with the
  20 newest messages and their authors was right.
- **Self-confirmation barely filters:** a second "are you sure" question agreed with 136 of 138 of its own fixes.
- **Measure agreement with a person** on ~80–100 real cases before a full run (one check reached 97.5%).
- Gemini can also read uploaded images (it named public figures from portraits, 100–215 s an answer). This runner
  doesn't upload files.

## Answers that aren't answers

| What comes back | What it means | What the runner does |
|---|---|---|
| "I seem to be encountering an error…", "Something went wrong" | Gemini is overloaded | asks again later |
| No text | nothing usable in the stream | asks again later |
| HTTP 405 on a session's first question | a quirk | asks again at once |
| HTTP 403 or 429 | the session was refused | reloads the page, drops a proxy, asks again later |
| BardErrorInfo 1060 | not offered in that country | drops the proxy; from the server's own address, stops the run |
| "I'm just a language model", "Я не могу помочь вам с этим…" | a canned refusal | **keeps it as an answer: filter these yourself** (~0.07% of 23M short questions in one run) |
| JSON cut off mid-way | a long answer stopped | with `--json`, asks again; otherwise check it yourself |

## Timings (A40 server, load ~190, measured 2026-12-08)

| Request | From the server | Through a proxy |
|---|---|---|
| Page load | 0.9 s | 4 s (median 2.6 s) |
| One-word answer | median 11 s, 90% under 41 s | median 8 s, 90% under 37 s |
| ~150-word answer | median 20 s, 90% under 42 s | median 17 s, 90% under 83 s |

Each request gets 60 s to connect, ends if its answer stalls for 60 s (`--timeout`), and takes 90 s at most
(`--max-time`). curl_cffi gives a streamed request no limit in all, and Python timeouts around its streams don't help
(closing waits for curl), so the limit in all is curl's own option.

## Running and watching

- Run detached and keep the PID:

  ```bash
  MALLOC_ARENA_MAX=2 setsid nohup .venv/bin/gemini run q.jsonl a.jsonl --proxies proxies.txt \
    --sessions 1200 --max-proxies 3000 > run.log 2>&1 < /dev/null & echo $! > run.pid
  ```

  Never as a long foreground ssh command: a dropped connection kills it.
- Read the progress line within the first minute, then regularly. Never hide it with `tail` or `grep -v`.
- Watch by PID: `while kill -0 $(cat run.pid) 2>/dev/null; do tail -n 1 run.log; sleep 15; done`. Never decide
  "running" or kill with `pgrep -f`/`pkill -f` on text that also appears in your own command line: it matches your
  own shell.
- Stop with `kill -INT $(cat run.pid)`: what's answered is saved, and the same command goes on from there.
- After any stop or kill, look for orphaned workers (parent PID 1) and end them: `ps -o pid,ppid,etime,args -u $USER`.
- Don't wait on tails: the runner cuts its own (30 s with nothing back) and asks what's left once more. But before
  building anything where a missing answer changes the result (merges, groupings), rerun for the leftovers: once,
  2,000 unanswered names left 23 copies of one person in a catalog.
- A worker can freeze for minutes inside the HTTP library; after a cut, the runner kills workers that haven't ended
  within 5 s.
- Answers files are JSON lines keyed by id, and a rerun skips answered ids: keep the ids stable.
- Answers are data: keep them out of git (the .gitignore drops `*.jsonl`) and delete what you no longer need.

## If you drive the server over ssh

- Send files and commands in separate steps. In zsh, a pipe and a heredoc on one command are joined, and the remote
  shell runs the file's contents as commands.
- Start long jobs on the server with `setsid nohup` and read their log in later commands.
- Remove any login, key or token you used for a job once it's done.
