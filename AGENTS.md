# Notes from running Gemini at scale

Information from the team's runs with this runner on the A40 server: measurements, settings that worked, how Gemini
behaves, and what went wrong. The commands are in README.md.

## The route

- The runner asks Gemini's own web app, signed out, over plain HTTP with a browser's TLS fingerprint. It costs nothing
  but time.
- It's the app's internal interface, not an API Google offers, so it can change without notice. The app's page also
  sends an attestation token over another channel; the plain request got answers without it (checked 2026-12-08).
- Answers take 5–90 s, which suits offline bulk work better than anything a person waits on.

## Trials

- A 100-question trial (`--limit 100`) showed the failure kinds and the speed well. Three questions weren't enough: a
  3-question test once suggested the route was dead while it worked.

## The A40 server

52 cores, 110 GB of RAM plus 159 GB of swap, one 4 TB spinning disk, an NVIDIA A40. It's shared: PostgreSQL (16 GB of
shared buffers), the team's services and collectors (load 30–280; one collector alone took ~35 GB), a proxy service
with ~130K local proxies, and teammates' GPU jobs. The runner doesn't use the GPU.

- The runner stops when available memory falls below `--min-memory` (4 GB by default). After such a stop, memory kept
  falling another 3–4 GB while the workers finished.
- 16,000 sessions with 128,000 questions in flight ran the machine out of memory within a minute; the kernel killed
  PostgreSQL and a teammate's GPU job. Up to ~4,000 own sessions and ~32,000 in flight ran without trouble.
- A big Gemini run beside the team's busy collectors once took free memory down to 4.4 GB and the load to 364 within
  seconds.
- The runner's workers set `oom_score_adj` to 1000, so the kernel ends them first when memory runs out.

## Settings that worked

| Job | `--sessions` | `--max-proxies` | `--in-flight` | Speed |
|---|---|---|---|---|
| Short questions (one word, small JSON) | 1,200 | 3,000 | 32,000 | 150–200K answers/min in the first minutes |
| Medium prompts (2–12 KB) | 4,000 | 4,000 | 16,000–32,000 | 80–156K/min |
| Long prompts (up to ~64K characters) | 4,000 | 4,000 | 16,000 | 60–76K/min |
| Own address only, short prompts | 4,000 | – | 16,000 | 100–110K/min |
| Own address only, 6–10K-character prompts | 4,000 | – | 16,000 | 30–50K/min, a fifth of answers over 45 s |

- `--per-session` 4 is the default: at 32 a session, a third of the asks failed.
- `--processes` defaults to cores − 2 (50 here).
- Workers held 28–36 GB at 16–32K in flight with medium prompts. Long prompts at 32K in flight took them to 45 GB,
  hence 16K in the table.
- Long runs used `MALLOC_ARENA_MAX=2`.

## Speed limits

- **One address:** Gemini serves about 1,400 short answers a second to one address and queues the rest. Answers slowed
  from ~17 s to ~30 s as in-flight grew. More speed came from proxies, not from more sessions.
- **503 storms:** with short prompts, 4,000 own sessions drew HTTP 503 by the hundred thousand after 4–5 minutes, and
  the rate fell under half its best. Fresh sessions were fast again: stopping the run and starting it again helped, and
  the rerun skipped the answered questions. Long prompts were fine at 4,000 sessions.
- **Working proxies are the ceiling:** 127K answers/min at 24K in flight through ~5,700 working proxies, with the CPU
  at ~40%. JSON answers from the own address and proxies together reached 337K/min.
- **It varies by day:** on a bad day the server's own address got mostly error texts while proxies still worked.
- **From an office laptop** answers were slower (20–80 s) and less reliable than from the server.

## Proxies on the A40

The team's proxy service keeps ~130K local SOCKS proxies on 127.1.x.1 ports (sing-box running public VPN configs). A
list for `--proxies` comes from the listening ports; an empty list means the service is off:

```bash
ss -ltnH | awk '{print $4}' | grep '^127\.1\.' | sed 's#^#socks5h://#' > proxies.txt
```

- About 10% of them load Gemini's page and ~7% answer. A third of those that load are in countries where Gemini isn't
  offered (BardErrorInfo 1060). On 2026-12-08: 400 tested, 40 loaded the page, 27 answered, 12 not offered.
- Dead proxies fail in under a second; ~3% hang until the 60 s connect timeout.
- Free VPN configs die within about an hour. The service refreshes its lists every 30 minutes and restarts the sing-box
  groups that changed, which ends the sessions through them (once 3,966 working proxies fell to 298 in a minute). The
  runner drops failing proxies and tests more, so long runs show dips.
- sing-box's memory grows with traffic: 15–22 GB, more after a day of heavy use. `--max-proxies` caps how many
  proxies a run uses.
- `proxies.txt.worked` keeps the proxies that worked, and the next run tests them first; after a refresh the same
  ports carry other configs.
- Certificates aren't checked through proxies: many free VPNs fail the check.
- Plain public (non-VPN) proxies: ~0.2% worked, and slowly.

## How Gemini answers

- In the question's language: 49 of 50 in a mixed-language test.
- Asked for JSON only, in a given shape, it mostly answers with that JSON; `--json` asks again when an answer doesn't
  parse. Long outputs sometimes stop mid-way and leave broken JSON; smaller batches made that rare.
- Numbered batches worked up to ~20 items or ~8,000 characters a question. With 100 single words a question, 3 answers
  of 20 had broken or misaligned JSON.
- Long texts get skimmed. A 15K-character text in one question was fine; a 62K one answered in ~20 s but missed things
  that a 4-piece run found. Pieces of ~15K plus a question that merges their answers did better.
- Lists stop early unless the prompt says to list every one, however many there are.
- Exclusions written as their own paragraph, after the list of what to include, were followed. The same exclusion as a
  sentence inside the list was ignored.
- The same name comes back in many spellings across answers unless the prompt fixes one spelling and script.
- Context (a title, a description) improved names. Page footers and link lists in the text came back as noise, and
  links came back rewritten as markdown.
- Judgments made from thin samples (a few short messages) were often wrong; with the 20 newest messages and their
  authors they held up.
- A second "are you sure?" question agreed with 136 of 138 of its own corrections, so it added little.
- Its labels agreed with a person's on 97.5% of one 84-case check.
- It searches the web for some answers and may cite sources ("[cite: 1]").
- It reads uploaded images (it named public figures from portraits, in 100–215 s). This runner doesn't upload files.

## Answers that aren't answers

| What comes back | What it means | What the runner does |
|---|---|---|
| "I seem to be encountering an error…", "Something went wrong" | Gemini is overloaded | asks again later |
| No text | nothing usable in the stream | asks again later |
| HTTP 405 on a session's first question | a quirk | asks again at once |
| HTTP 403 or 429 | the session was refused | reloads the page, drops a proxy, asks again later |
| BardErrorInfo 1060 | not offered in that country | drops the proxy; from the server's own address, stops the run |
| "I'm just a language model", "Я не могу помочь вам с этим…" | a canned refusal | keeps it as an answer (~0.07% of 23M short questions in one run) |
| JSON cut off mid-way | a long answer stopped | with `--json`, asks again; otherwise keeps it |

## Timings (A40 server, load ~190, measured 2026-12-08)

| Request | From the server | Through a proxy |
|---|---|---|
| Page load | 0.9 s | 4 s (median 2.6 s) |
| One-word answer | median 11 s, 90% under 41 s | median 8 s, 90% under 37 s |
| ~150-word answer | median 20 s, 90% under 42 s | median 17 s, 90% under 83 s |

Each request gets 60 s to connect, ends if its answer stalls for 60 s (`--timeout`), and takes 90 s at most
(`--max-time`). curl_cffi gives a streamed request no limit in all, and Python timeouts around its streams didn't help
(closing waits for curl), so the limit in all is curl's own option.

## Runs and processes

- Runs started with `setsid nohup … &` and a log file survived dropped ssh connections; a run in a foreground ssh
  command ends with the connection.
- The progress line comes every 2 s, so a stuck run shows within a minute. Progress filtered out with `tail` or
  `grep -v` once hid a run that was stuck for 9 minutes.
- `pgrep -f` and `pkill -f` patterns that also appear in a watcher's own command line match the watcher's shell, so a
  finished job looked like it was still running. Watching the PID (`kill -0 <pid>`) doesn't have that problem.
- `kill -INT <pid>` stops a run and saves what's answered; the same command later goes on from there.
- A run stopped while it was starting its workers once left them running with parent PID 1, still asking, with no
  memory check; `ps -o pid,ppid,etime,args -u $USER` shows them.
- The last 1–2% of a run used to take minutes. The runner cuts that tail after 30 s with nothing back (`--tail`) and
  asks what's left once more with fresh sessions; anything still left goes to the next run. Results that need every
  item answered showed gaps until the leftovers were asked again.
- A worker can freeze for minutes inside the HTTP library; after a cut, the runner kills workers that haven't ended
  within 5 s.
- A command that was rejected, interrupted or timed out has kept running before, and a second copy then wrote into the
  same output. `flock` on a lock file keeps a second copy from starting.
- Answers files are JSON lines keyed by id, and a rerun skips the answered ids, so stable ids let a run go on where it
  stopped. The .gitignore leaves `*.jsonl` out of git.

## ssh

- In zsh, a pipe and a heredoc on the same command are joined into one input: a remote `bash -s` then ran the piped
  file's contents as commands. Copying files and running commands in separate ssh calls avoided that.
