#!/usr/bin/env python3
"""Persistent dispatch daemon: holds ONE resumed agy remote session open
and runs bash-mode commands in the Antigravity VM on demand.

Resume overhead (~60-90s) is paid once at daemon start; each dispatch is
then just: press !, type command, wait for its unique END marker.
No Gemini model message is ever sent. Commands are serialized (the VM
DeepSeek session file is shared state).

Protocol: unix socket, one JSON line in / one JSON line out.
  {"cmd": "<bash>"}                 -> {"ok":bool,"exit":int,"out":str,"secs":f}
  {"op": "status"}                  -> {"ok":true,"uptime_s":...,"dispatches":n}
  {"op": "stop"}                    -> {"ok":true} then daemon exits
"""
import base64, fcntl, json, os, pty, re, select, signal, socket, struct
import sys, termios, threading, time, uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOCK = HERE / ".ds_daemon.sock"
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-B]|\r")
TITLE_SEARCH = os.environ.get("DS_CONV_TITLE", "")  # substring of your remote conversation title; empty = most recent
CONV_ID = os.environ.get("DS_CONV_ID", "")  # exact remote conversation id with a running environment; skips /resume picker


def wrap_command(cmd, tok):
    """Single-line terminal-safe wrapper for a bash command.

    The command is base64-encoded and decoded in the VM, so multiline
    scripts (and quotes/newlines generally) survive being typed into
    the terminal UI. Inlining a multiline cmd into ``{ cmd; }``
    breaks: the UI submits lines separately and the trailing ``; }``
    is a bash syntax error, hanging the dispatch until timeout.
    Pipeline exit status is the decoded script's exit status.
    Note the typed line still has a practical length limit: upload
    large payloads in ~2000-char base64 chunks (as --install does),
    not as one giant line.
    """
    b64 = base64.b64encode(cmd.encode()).decode()
    # Redirect to a VM file and print only the first CHUNK lines: the TUI
    # collapses long output ("<output +172 lines>"), silently losing most
    # of it (live: seq 1 200 -> ~28 lines). Session.run fetches the rest
    # in CHUNK-line ranges when DSLINES reports more.
    return (f"echo DSSTART_{tok}; {{ echo {b64} | base64 -d | bash; }} "
            f"> /tmp/ds_{tok}.out 2>&1; ec=$?; echo DSPAYLOAD_$((40+2)); "
            f"head -n {CHUNK} /tmp/ds_{tok}.out; "
            f"echo DSEND_{tok}:$ec:$(wc -l < /tmp/ds_{tok}.out)")

CHUNK = 25

class Session:
    def __init__(self):
        self.lock = threading.Lock()
        self.dispatches = 0
        self.started = time.time()
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(os.path.expanduser("~")); os.environ["TERM"] = "xterm-256color"
            argv = ["agy", "--remote-agent", "--model", "gemini-helium-low"]
            if CONV_ID:
                argv += ["--conversation", CONV_ID]
            os.execv(os.path.expanduser("~/.local/bin/agy"), argv)
        self.pid, self.fd = pid, fd
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 220, 0, 0))
        self._drain(4, 90)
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

    def run(self, cmd, timeout_s=1800):
        """Run one bash-mode command; return (exit, clean_output, secs).

        Output beyond CHUNK lines is fetched from the VM output file in
        CHUNK-line ranges (TUI collapses long output). Timeout returns
        exit 124 with a clear marker instead of None/garbage."""
        with self.lock:
            code, out, secs, tok, total = self._run_locked(cmd, timeout_s)
            if code is None:
                return 124, out or f"[ds_daemon timeout after {timeout_s}s]", secs
            if total and total > CHUNK:
                parts = [out]
                for lo in range(CHUNK + 1, total + 1, CHUNK):
                    hi = min(lo + CHUNK - 1, total)
                    _, chunk, csecs, _, _ = self._run_locked(
                        f"sed -n '{lo},{hi}p' /tmp/ds_{tok}.out", 300)
                    parts.append(chunk); secs = round(secs + csecs, 1)
                out = "\n".join(p for p in parts if p)
            return code, out, secs

    def _run_locked(self, cmd, timeout_s=1800):
        if True:
            tok = uuid.uuid4().hex[:12]
            wrapped = wrap_command(cmd, tok)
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
            self._drain(0.5, 8)  # let UI settle back to prompt
            self.dispatches += 1
            # extract between last START marker line and END marker
            start = buf.rfind(f"DSSTART_{tok}")
            body = buf[start:] if start >= 0 else buf
            body = body.split("\n", 1)[-1]
            body = end_re.split(body)[0]
            if "DSPAYLOAD_42" in body:
                body = body.rsplit("DSPAYLOAD_42", 1)[-1]
            lines = [l.replace("\b", "").rstrip() for l in body.splitlines()
                     if l.strip() and not any(c in l for c in "⣾⣽⣻⢿⡿⣟⣯⣷")
                     and "Generating" not in l and "Loading" not in l
                     and "Working" not in l and "esc to" not in l
                     and "Auto is now" not in l and "Shift+Tab" not in l
                     and "for shortcuts" not in l and set(l.strip()) != {"─"}
                     and "<output +" not in l and "DSEND_" not in l
                     and l.strip() not in (">", "●", "rating")]
            return exit_code, "\n".join(lines).strip(), round(time.time() - t0, 1), tok, total_lines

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
    srv.bind(str(SOCK)); srv.listen(8)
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
                        "dispatches": sess.dispatches}
            elif req.get("op") == "stop":
                conn.sendall(b'{"ok": true}\n')
                sess.close(); SOCK.unlink(missing_ok=True)
                os._exit(0)
            elif req.get("cmd"):
                code, out, secs = sess.run(req["cmd"],
                                           int(req.get("timeout_s", 1800)))
                resp = {"ok": code == 0, "exit": code, "out": out, "secs": secs}
            else:
                resp = {"ok": False, "error": "cmd or op required"}
            conn.sendall((json.dumps(resp) + "\n").encode())
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()

if __name__ == "__main__":
    raise SystemExit(main())
