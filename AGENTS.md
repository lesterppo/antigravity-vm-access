# AGENTS.md

Direct Antigravity VM access (raw `--bash` dispatch, no model/quota) +
DeepSeek agent inside the VM. Renamed from antigravity-deepseek-remote. — driving DeepSeek in an Antigravity remote VM

You are an AI agent with shell access. This repo lets you run tasks on
DeepSeek (user's own API key) inside the user's Google Antigravity Remote
Agent VM, spending **zero Gemini quota** per dispatch.

## Contract

Prerequisites (user-owned, do not fake them):
- `agy` CLI installed and signed in on this machine.
- A remote Antigravity conversation/environment already exists.
- DeepSeek key saved as an Antigravity **Network secret**: host
  `api.deepseek.com`, Bearer, placeholder env var `DEEPSEEK_API_KEY`.
  Never ask the user to paste the key in chat or a file.

Setup:
```bash
export DS_CONV_TITLE="<substring of the remote conversation title>"
python3 ds_remote.py --install   # expect probe {"ok": true, ...}
```

Run work:
```bash
python3 ds_remote.py "task + acceptance criteria"  # sync turn, session memory
python3 ds_remote.py --bg "long task"              # continuous VM job
python3 ds_remote.py --wait <job_id>               # block until done
python3 ds_remote.py --bash '<shell>'              # inspect/verify yourself
python3 ds_remote.py --reset "new topic"           # fresh session
```
Default model `deepseek-flash`; `--model deepseek-v4-pro` for harder work.
Exit code 0 = dispatch succeeded; the agent's own summary + token usage are
printed. Verify claimed results yourself with `--bash` (run the tests, cat
the files) — do not relay unverified claims.

## Invariants

- Never send a Gemini chat message to the remote conversation to get work
  done; bash-mode dispatch is the whole point. Messaging a context-heavy
  conversation can cost several % of weekly quota.
- One active DeepSeek turn at a time (shared `.ds_session.json` in the VM).
  The daemon serializes sync dispatches; do not run a sync turn while a
  `--bg` job is running.
- Long sessions balloon prompt tokens. `--reset` per topic.
- The VM sees only a placeholder key; never print env secrets.

## Pitfalls (all hit live)

- A single-threaded dispatch daemon + short client timeout spawns a second
  daemon/CLI session while busy. This daemon is threaded with a
  single-instance guard; keep client status timeouts ≥30s.
- `A && B && nohup job & echo done` backgrounds the **whole chain** and the
  bash-mode terminal kills it. Use `;` separators and a `setsid` subshell
  (already done in `--bg`).
- Arbitrary placeholder Bearers are **not** overwritten by the secret proxy;
  the registered placeholder env-var value must be sent (ds_agent does).
- New remote conversations can fail with a running-environments limit;
  resume an existing conversation instead of creating one.
- Multiline `--bash` scripts must not be inlined into the typed terminal
  line (the UI submits lines separately; the wrapper's trailing `; }`
  becomes a syntax error and the dispatch hangs until timeout). The
  daemon base64-wraps every command (`wrap_command` in ds_daemon.py).
  The typed line also has a practical length limit (~40KB single line
  hung live): upload payloads in ~2000-char base64 chunks, as
  `--install` does.
- Typed-command echo contains your completion marker text; match
  `MARKER:<digits>` so only real output counts (daemon does this).

## Files

- `ds_agent.py` — runs in the VM; stdlib only; tools: shell + file read/write/list.
- `ds_daemon.py` — local persistent `agy` session + unix-socket dispatch.
- `ds_remote.py` — client CLI (see `--help`).
- `ds_web.py` — human Carbon-styled web chat on localhost:8765 (same session).
- `mobile.html` + `android/` — phone chat / WebView app; bridge needs LAN/Tailscale + token.
- `.agents/` — optional Antigravity skill + environment probe hook.
- `tests/test_ds_agent.py` — offline mock test, no key needed.

## Deep-test fixes 2026-12-27 (Lane B arxiv-lab run)
- `DS_CONV_ID=<id>` resumes exact conversation with running environment; /resume most-recent can pick one with no environment -> "send a message first to run bash commands" (sending = model activation, never do it). Daemon cwd is ~ (trusted workspace).
- Daemon resume measured 315-367s; ensure_daemon waits 900s. Single-instance flock held for process life (second daemon exits cleanly, no bind traceback).
- Long output: TUI collapses >~25 lines ("<output +N lines>") and eats first line per dispatch. wrap_command redirects to /tmp/ds_<tok>.out, prints computed sentinel DSPAYLOAD_42 + first 25 lines; daemon fetches rest in 25-line ranges. Live: seq 1 200 -> 200/200 lines (~86s).
- Client exit code = remote exit code (was flattened to 1). Timeout returns 124.
- `--put LOCAL REMOTE` / `--get REMOTE LOCAL`: chunked base64 transfer, sha256-verified. Single typed lines >~5KB take minutes; always chunk.
- Gemini Task VM direct agy login: usage works, cloud project listing denied ("cloud conversations are not enabled for this user") — entitlement is client-bound; Muse relay is the route.
- File transfer: `ds_transfer.py put|get` via a Google Drive folder shared (writer) with the VM gdrive account; set `DS_TRANSFER_FOLDER=<folder ID>` (no ID/account baked into the repo — 2026-12-28 deep test removed the hardcoded personal folder). Original bytes, sha256 verified before install/write, dirs tar.gz, Drive copy trashed after. 1MB ~25-30s dispatch-bound. gdrive shared-client quota 403 intermittent -> retry loop in transfer. Typed channel ~20 chars/s, never bulk-transfer through it; `--put`/`--get` are for small files only.

## Deep-test fixes 2026-12-28
- Long-output line count uses awk NR (wc -l dropped a final line without trailing newline); payload sentinel is per-dispatch unique (fixed DSPAYLOAD_42 in user output truncated extraction); blank lines and Working/Loading/Generating content lines survive extraction; VM output file cleaned up after chunk fetch; chunk-fetch failure and timeout are marked in output.
- `--get` never writes unverified bytes (missing remote file previously wrote garbage locally); `--put`/`--get`/install quote VM paths (~/ still expands), check every chunk, install compares sha256 client-side. `--wait` returns the job exit code; invalid job ids rejected.
- `ds_transfer.py`: unique staging payload, missing remote fails fast (previously returned a stale payload silently), sha256 verified in-VM before install/extract (previously after), tar extraction uses the data filter, Drive-copy trash failures warn.
- Env-less conversation (`send a message first...`) now fails fast with exit 69 instead of burning the full dispatch timeout (live 2026-12-28: 248s timeout before the fix).
- Daemon: socket chmod 600, handler errors return JSON instead of hanging the client, agy resolved via AGY_BIN/PATH fallback with a clear startup error, client fails fast if the daemon dies during resume and warns when DS_CONV_ID/TITLE would not retarget a running daemon. Exec bits restored on ds_daemon.py/ds_remote.py (lost via API writes), ds_transfer.py executable, .ds_daemon.lock gitignored.

## Cross-reference: arxiv-lab Lane B

Driver tooling for arxiv-lab's agent-track Lane B (Muse agent +
Antigravity remote VM direct, no model) and variant B2 (DeepSeek
in-VM). Protocol of record: `lesterppo/arxiv-lab`
`workflow/AGENT-TRACK-LANES.md` + `workflow/ANTIGRAVITY-VM.md`;
setup summary in this repo's README ("arxiv-lab Lane B"). Lane B
rules that bind here: bash-mode dispatch only (never a Gemini chat
message), batch one script per dispatch, sha256-verify every fetch,
byte-identical results.json before landing. Transfer routes:
--put/--get small files only (typed channel ~100 chars/s, raw
4000-char chunks since 2026-12-28; 4KB put 91s), ds_transfer.py
Drive route for bulk (needs DS_TRANSFER_FOLDER + VM gdrive login).
