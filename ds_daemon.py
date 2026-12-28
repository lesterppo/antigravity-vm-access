#!/usr/bin/env python3
"""Persistent dispatch daemon: holds ONE resumed agy remote session open
and runs bash-mode commands in the Antigravity VM on demand.

Resume overhead (measured 315-367s live) is paid once at daemon start;
each dispatch is
then just: press !, type command, wait for its unique END marker.
No Gemini model message is ever sent. Commands are serialized (the VM
DeepSeek session file is shared state).

Protocol: unix socket, one JSON line in / one JSON line out.
  {"cmd": "<bash>"}                 -> {"ok":bool,"exit":int,"out":str,"secs":f}
  {"op": "status"}                  -> {"ok":true,"uptime_s":...,"dispatches":n}
  {"op": "stop"}                    -> {"ok":true} then daemon exits
"""
import base64, fcntl, hashlib, json, os, pty, re, select, shutil, signal
import socket, struct, sys, termios, threading, time, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOCK = HERE / ".ds_daemon.sock"
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-B]|\r")
TITLE_SEARCH = os.environ.get("DS_CONV_TITLE", "")  # substring of your remote conversation title; empty = most recent
CONV_ID = os.environ.get("DS_CONV_ID", "")  # exact remote conversation id with a running environment; skips /resume picker


CHUNK = 25  # TUI collapses output beyond ~25 lines; fetch the rest in ranges


def payload_sentinel(tok):
    """Unique per-dispatch marker printed just before the payload.

    The typed line contains only an arithmetic expression, never the
    literal marker, so the terminal echo cannot match it; and because it
    is derived from the random token, user output containing a fixed
    string like DSPAYLOAD_42 cannot truncate the extraction."""
    n = int(hashlib.sha256(tok.encode()).hexdigest()[:12], 16)
    return f"DSPAYLOAD_{n}", n


RAW_OK = re.compile(r"^[A-Za-z0-9 +/=_\.\-'\">&;~$]+$")


def wrap_command(cmd, tok, raw=False):
    """Single-line terminal-safe wrapper for a bash command.

    The command is base64-encoded and decoded in the VM, so multiline
    scripts (and quotes/newlines generally) survive being typed into
    the terminal UI. Inlining a multiline cmd into ``{ cmd; }``
    breaks: the UI submits lines separately and the trailing ``; }``
    is a bash syntax error, hanging the dispatch until timeout.
    Pipeline exit status is the decoded script's exit status.
    Note the typed line still has a practical length limit: upload
    large payloads in raw 4000-char base64 chunks (as --put does),
    not as one giant line.

    Output is redirected to a VM file and only the first CHUNK lines
    are printed: the TUI collapses long output ("<output +172 lines>"),
    silently losing most of it (live: seq 1 200 -> ~28 lines).
    Session.run fetches the rest in CHUNK-line ranges when the DSEND
    line count reports more. Line count uses awk NR, not wc -l, so a
    final line without a trailing newline is still counted/fetched.
    The VM output file is removed here when it fits in one chunk, and
    by Session.run after the last chunk fetch otherwise.
    """
    _, n = payload_sentinel(tok)
    if raw:
        # Caller guarantees a single-line terminal-safe command (upload
        # chunks: echo <base64> >> path). Skipping the base64 wrap saves
        # 33% of typed characters on the ~100 chars/s typed channel.
        if not RAW_OK.match(cmd):
            raise ValueError("raw command outside safe charset")
        inner = cmd
    else:
        b64 = base64.b64encode(cmd.encode()).decode()
        inner = f"echo {b64} | base64 -d | bash"
    return (f"echo DSSTART_{tok}; {{ {inner}; }} "
            f"> /tmp/ds_{tok}.out 2>&1; ec=$?; echo DSPAYLOAD_$(({n - 1}+1)); "
            f"head -n {CHUNK} /tmp/ds_{tok}.out; "
            f"n=$(awk 'END{{print NR}}' /tmp/ds_{tok}.out); "
            f"[ \"$n\" -le {CHUNK} ] && rm -f /tmp/ds_{tok}.out; "
            f"echo DSEND_{tok}:$ec:$n")



def extract_output(buf, tok):
    """Payload text between the sentinel and DSEND marker, TUI chrome removed."""
    end_re = re.compile(rf"DSEND_{tok}:(\d+):(\d+)")
    start = buf.rfind(f"DSSTART_{tok}")
    body = buf[start:] if start >= 0 else buf
    body = body.split("\n", 1)[-1]
    body = end_re.split(body)[0]
    sentinel, _ = payload_sentinel(tok)
    if sentinel in body:
        body = body.rsplit(sentinel, 1)[-1]
    # Drop only TUI chrome, not payload: blank lines and content lines
    # merely containing Working/Loading/Generating survive.
    chrome = re.compile(r"^\s*(Generating|Loading|Working)(\.|…|\s+esc\b|$)")
    lines = [l.replace("\b", "").rstrip() for l in body.splitlines()
             if not any(c in l for c in "⣾⣽⣻⢿⡿⣟⣯⣷")
             and not chrome.match(l)
             and "esc to" not in l
             and "Auto is now" not in l and "Shift+Tab" not in l
             and "for shortcuts" not in l and set(l.strip()) != {"─"}
             and "<output +" not in l and "DSEND_" not in l
             and l.strip() not in (">", "●", "rating")]
    # Drop only the framing newlines (after sentinel / before DSEND);
    # payload blank lines at chunk edges survive.
    if lines and lines[0] == "":
        lines = lines[1:]
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return "\n".join(lines)

class Session:
    def __init__(self):
        self.lock = threading.Lock()
        self.dispatches = 0
        self.started = time.time()
        agy = (os.environ.get("AGY_BIN")
               or (os.path.expanduser("~/.local/bin/agy")
                   if os.path.exists(os.path.expanduser("~/.local/bin/agy"))
                   else shutil.which("agy")))
        if not agy:
            raise SystemExit("agy CLI not found: install Antigravity CLI, "
                             "sign in, or set AGY_BIN to its path")
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(os.path.expanduser("~")); os.environ["TERM"] = "xterm-256color"
            argv = ["agy", "--remote-agent", "--model", "gemini-helium-low"]
            if CONV_ID:
                argv += ["--conversation", CONV_ID]
            os.execv(agy, argv)
        self.pid, self.fd = pid, fd
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 220, 0, 0))
        self._drain(4, 90)
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            raise SystemExit(f"agy exited during startup (status {status}); "
                             "check `agy usage` / sign-in on this machine")
        if CONV_ID:
            self._drain(8, 300)  # loading existing conversation/environment
            return
        os.write(fd, b"/resume\r"); self._drain(5, 120)
        if TITLE_SEARCH:
            os.write(fd, TITLE_SEARCH.encode()); self._drain(3, 60)
        os.write(fd, b"\r"); self._drain(8, 300)

    def _read_some(self, timeout=0.5):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return ""
        try:
            chunk = os.read(self.fd, 65536)
        except OSError:
            return ""
        return ANSI.sub("", chunk.decode("utf-8", "replace"))

    def _drain(self, idle_s, max_s):
        out, last, start = "", time.time(), time.time()
        while time.time() - start < max_s:
            s = self._read_some(0.5)
            if s:
                out += s; last = time.time()
            elif time.time() - last >= idle_s and out:
                break
        return out

    def run(self, cmd, timeout_s=1800, raw=False):
        """Run one bash-mode command; return (exit, clean_output, secs).

        Output beyond CHUNK lines is fetched from the VM output file in
        CHUNK-line ranges (TUI collapses long output). Timeout returns
        exit 124 with a clear marker instead of None/garbage."""
        with self.lock:
            code, out, secs, tok, total = self._run_locked(cmd, timeout_s, raw)
            if code == 70:  # terminal closed before start: safe to retry
                time.sleep(5)
                code, out, secs2, tok, total = self._run_locked(cmd, timeout_s, raw)
                secs = round(secs + secs2, 1)
            if code is None:
                marker = f"[ds_daemon timeout after {timeout_s}s]"
                return 124, f"{out}\n{marker}".strip(), secs
            if total and total > CHUNK:
                parts = [out]
                for lo in range(CHUNK + 1, total + 1, CHUNK):
                    hi = min(lo + CHUNK - 1, total)
                    last = hi >= total
                    ccode, chunk, csecs, _, _ = self._run_locked(
                        f"sed -n '{lo},{hi}p' /tmp/ds_{tok}.out"
                        + (f"; rm -f /tmp/ds_{tok}.out" if last else ""), 120)
                    if ccode == 70:
                        time.sleep(5)
                        ccode, chunk, csecs2, _, _ = self._run_locked(
                            f"sed -n '{lo},{hi}p' /tmp/ds_{tok}.out"
                            + (f"; rm -f /tmp/ds_{tok}.out" if last else ""), 120)
                        csecs = round(csecs + csecs2, 1)
                    if ccode != 0:
                        chunk = (chunk + f"\n[ds_daemon: chunk fetch failed "
                                 f"for output lines {lo}-{hi}]").strip()
                    parts.append(chunk); secs = round(secs + csecs, 1)
                out = "\n".join(parts)
            return code, out, secs

    def _run_locked(self, cmd, timeout_s=1800, raw=False):
        tok = uuid.uuid4().hex[:12]
        wrapped = wrap_command(cmd, tok, raw=raw)
        t0 = time.time()
        os.write(self.fd, b"!"); time.sleep(0.25)
        self._drain(0.25, 5)
        data = wrapped.encode()
        for j in range(0, len(data), 1000):
            os.write(self.fd, data[j:j+1000]); time.sleep(0.02)
        os.write(self.fd, b"\r")
        buf, end_re = "", re.compile(rf"DSEND_{tok}:(\d+):(\d+)")
        exit_code = None; total_lines = None
        while time.time() - t0 < timeout_s:
            s = self._read_some(0.2)
            if s:
                buf += s
                m = end_re.search(buf)
                # typed-command echo contains DSEND_tok:$? (no digits),
                # so a digit match is the real completion marker; but
                # require the START marker output first to be safe.
                if m and f"DSSTART_{tok}" in buf[:m.start()]:
                    exit_code = int(m.group(1)); total_lines = int(m.group(2)); break
                if "remote terminal closed" in buf:
                    # Terminal died before the command started (live
                    # 2026-12-28, mid chunk-fetch): exit 70 so run()
                    # retries once instead of burning the full timeout.
                    exit_code = 70; total_lines = 0; break
                if "send a message first to run bash commands" in buf:
                    # Conversation has no running environment (e.g.
                    # /resume most-recent picked the wrong one). Fail
                    # fast with exit 69 instead of burning the whole
                    # dispatch timeout; never send a model message.
                    exit_code = 69; total_lines = 0; break
        self._drain(0.5, 8)  # let UI settle back to prompt
        self.dispatches += 1
        return exit_code, extract_output(buf, tok), round(time.time() - t0, 1), tok, total_lines

    def close(self):
        try:
            os.kill(self.pid, signal.SIGINT); time.sleep(1)
            os.kill(self.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

def main():
    # Single-instance guard held for process life: Session() init takes
    # minutes, and a second daemon spawned meanwhile used to crash with
    # Address-already-in-use at bind (after its own full resume).
    lock_fd = os.open(HERE / ".ds_daemon.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("daemon already running; exiting"); return 0
    if SOCK.exists():
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(3); s.connect(str(SOCK))
            s.sendall(b'{"op":"status"}\n')
            if s.recv(4096):
                print("daemon already running; exiting"); return 0
        except OSError:
            pass
        SOCK.unlink()
    sess = Session()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCK)); os.chmod(SOCK, 0o600); srv.listen(8)
    print(f"ds_daemon ready pid={os.getpid()} sock={SOCK}", flush=True)
    def handle(conn):
        with conn:
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            try:
                req = json.loads(data or b"{}")
            except json.JSONDecodeError:
                req = {}
            if req.get("op") == "status":
                resp = {"ok": True, "uptime_s": round(time.time() - sess.started),
                        "dispatches": sess.dispatches,
                        "conv_id_set": bool(CONV_ID),
                        "conv_title_set": bool(TITLE_SEARCH)}
            elif req.get("op") == "stop":
                conn.sendall(b'{"ok": true}\n')
                sess.close(); SOCK.unlink(missing_ok=True)
                os._exit(0)
            elif req.get("cmd"):
                try:
                    code, out, secs = sess.run(req["cmd"],
                                               int(req.get("timeout_s", 1800)),
                                               raw=bool(req.get("raw")))
                    resp = {"ok": code == 0, "exit": code, "out": out, "secs": secs}
                except Exception as e:  # never leave the client hanging
                    resp = {"ok": False, "exit": 1, "secs": 0,
                            "out": f"[ds_daemon error: {type(e).__name__}: {e}]"}
            else:
                resp = {"ok": False, "error": "cmd or op required"}
            conn.sendall((json.dumps(resp) + "\n").encode())
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()

if __name__ == "__main__":
    raise SystemExit(main())
