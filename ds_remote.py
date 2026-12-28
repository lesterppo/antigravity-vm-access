#!/usr/bin/env python3
"""Direct DeepSeek channel into the Antigravity remote VM, zero Gemini.

A persistent daemon (ds_daemon.py) holds the resumed agy session open, so
dispatches skip the ~2min resume. DeepSeek keeps a persistent multi-turn
session in the VM (/home/antigravity/.ds_session.json) and operates the VM
via full shell + file tools.

Usage:
  ds_remote.py "task" [--model deepseek-flash] [--reset]   # sync turn
  ds_remote.py --bg "long task"                            # VM background job
  ds_remote.py --poll <job_id> | --wait <job_id>
  ds_remote.py --bash "shell command"                      # raw VM shell
  ds_remote.py --put LOCAL REMOTE | --get REMOTE LOCAL     # sha256-verified
  ds_remote.py --install | --status | --stop-daemon
Exit code mirrors the remote command (timeout = 124).
"""
import argparse, base64, hashlib, json, os, re, shlex, socket
import subprocess, sys, time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOCK = HERE / ".ds_daemon.sock"

def call(req, timeout=1900):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(SOCK))
    s.sendall((json.dumps(req) + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    if not data.strip():
        raise ConnectionError("daemon closed the connection without replying")
    return json.loads(data)

def _warn_conv_mismatch(status):
    # A running daemon keeps the conversation it resumed with; env vars
    # set for this client do not retarget it.
    if os.environ.get("DS_CONV_ID") and not status.get("conv_id_set"):
        print("[ds_remote] warning: daemon already running without "
              "DS_CONV_ID; --stop-daemon first to retarget it",
              file=sys.stderr)
    if os.environ.get("DS_CONV_TITLE") and not status.get("conv_title_set") \
            and not status.get("conv_id_set"):
        print("[ds_remote] warning: daemon already running without "
              "DS_CONV_TITLE; --stop-daemon first to retarget it",
              file=sys.stderr)
    return status


def ensure_daemon():
    try:
        return _warn_conv_mismatch(call({"op": "status"}, timeout=30))
    except (OSError, json.JSONDecodeError):
        pass
    log = open(HERE / ".ds_daemon.log", "ab")
    proc = subprocess.Popen([sys.executable, str(HERE / "ds_daemon.py")],
                            stdout=log, stderr=log, start_new_session=True,
                            cwd=HERE)
    print("[ds_remote] starting daemon (one-time resume, live ~360s)...",
          file=sys.stderr)
    for _ in range(180):  # resume measured 320-367s; 60x5s gave false failure
        time.sleep(5)
        if proc.poll() is not None:
            tail = (HERE / ".ds_daemon.log").read_bytes()[-2000:]
            raise SystemExit("daemon exited during startup:\n"
                             + tail.decode("utf-8", "replace"))
        try:
            return _warn_conv_mismatch(call({"op": "status"}, timeout=30))
        except (OSError, json.JSONDecodeError):
            continue
    raise SystemExit("daemon did not come up; see .ds_daemon.log")

def bash(cmd, timeout_s=1800, raw=False):
    ensure_daemon()
    r = call({"cmd": cmd, "timeout_s": timeout_s, "raw": raw},
             timeout=timeout_s + 120)
    return r

def agent_cmd(task, model, reset=False):
    b64 = base64.b64encode(task.encode()).decode()
    rm = "rm -f .ds_session.json; " if reset else ""
    return (f"cd /home/antigravity && {rm}python3 ds_agent.py "
            f"--session .ds_session.json --model {shlex.quote(model)} "
            f"\"$(echo {b64} | base64 -d)\"")

def _exit_code(r):
    e = r.get("exit")
    return e if isinstance(e, int) and 0 <= e <= 255 else 1


def parse_get_output(out):
    """Parse `--get` VM output: '<sha256>  <path>' line, then base64.

    Raises ValueError on anything else (e.g. sha256sum error text for a
    missing remote file) so callers never write garbage locally."""
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if not lines or not re.fullmatch(r"[0-9a-f]{64}", lines[0].split()[0]):
        raise ValueError(f"unexpected --get output: {out[:200]!r}")
    sha = lines[0].split()[0]
    data = base64.b64decode("".join(lines[1:]), validate=True)
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("sha256 mismatch in --get payload")
    return sha, data


def _qpath(remote):
    """Quote a VM path, keeping a leading ~/ expandable."""
    if remote == "~":
        return '"$HOME"'
    if remote.startswith("~/"):
        return '"$HOME"/' + shlex.quote(remote[2:])
    return shlex.quote(remote)


def _upload_chunks(data, remote):
    """Chunked base64 upload commands for `remote` (VM path, quoted)."""
    b64 = base64.b64encode(data).decode()
    q = _qpath(remote)
    parent = _qpath(str(Path(remote).parent))
    # Raw (unwrapped) 4000-char chunks: the typed channel runs at
    # ~100 chars/s, so --put is practical only for small files
    # (measured 2026-12-28: 4KB in 108s wrapped/2000-char). For
    # anything larger use ds_transfer.py (Drive) instead.
    cmds = [f"mkdir -p {parent} && echo {b64[:4000]} > {q}.b64"]
    cmds += [f"echo {b64[i:i+4000]} >> {q}.b64"
             for i in range(4000, len(b64), 4000)]
    cmds.append(f"base64 -d {q}.b64 > {q} && rm -f {q}.b64 && sha256sum {q}")
    return cmds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task", nargs="?")
    ap.add_argument("--model", default="deepseek-flash")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--bg", action="store_true", help="run as VM background job")
    ap.add_argument("--poll", metavar="JOB")
    ap.add_argument("--wait", metavar="JOB")
    ap.add_argument("--bash", metavar="CMD")
    ap.add_argument("--timeout", type=int, default=1800, help="dispatch timeout seconds (stuck-daemon guard)")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--put", nargs=2, metavar=("LOCAL", "REMOTE"),
                    help="upload small file to VM in raw 4000-char base64 chunks, sha256-verified (large files: ds_transfer.py)")
    ap.add_argument("--get", nargs=2, metavar=("REMOTE", "LOCAL"),
                    help="download file from VM (base64 via bash), sha256-verified")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--stop-daemon", action="store_true")
    a = ap.parse_args()

    if a.stop_daemon:
        try: print(call({"op": "stop"}, timeout=10))
        except OSError: print("daemon not running")
        return 0
    if a.status:
        print(ensure_daemon()); return 0
    if a.install:
        data = (HERE / "ds_agent.py").read_bytes()
        b64 = base64.b64encode(data).decode()
        cmds = [f"cd /home/antigravity && echo {b64[:4000]} > ds_agent.py.b64"]
        cmds += [f"echo {b64[i:i+4000]} >> ds_agent.py.b64"
                 for i in range(4000, len(b64), 4000)]
        cmds.append("base64 -d ds_agent.py.b64 > ds_agent.py && "
                    "rm -f ds_agent.py.b64 && sha256sum ds_agent.py && "
                    "python3 ds_agent.py --probe")
        sha = hashlib.sha256(data).hexdigest()
        print("local sha256", sha, file=sys.stderr)
        for c in cmds:
            r = bash(c, raw=True)
            if not r["ok"]:
                print(r["out"]); return _exit_code(r)
        print(r["out"])
        if sha not in r["out"]:
            print("[ds_remote] install sha256 mismatch", file=sys.stderr)
            return 1
        return 0
    if a.put:
        local, remote = a.put
        data = Path(local).read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if len(data) > 16384:
            print(f"[ds_remote] warning: --put of {len(data)} bytes over the "
                  f"typed channel takes ~{len(data) // 60}s; ds_transfer.py "
                  f"(Drive) is the bulk route", file=sys.stderr)
        for c in _upload_chunks(data, remote):
            r = bash(c, raw=True)
            if not r["ok"]:
                print(r["out"]); return _exit_code(r)
        print(r["out"]); print(f"local sha256 {sha}", file=sys.stderr)
        return 0 if sha in r["out"] else 1
    if a.get:
        remote, local = a.get
        # wrap at 76: one long line is truncated by TUI width and defeats
        # daemon line-chunking (live wedge on 5KB file)
        q = _qpath(remote)
        r = bash(f"sha256sum {q} && base64 -w 76 {q}")
        if not r["ok"]:
            print(r["out"]); return _exit_code(r)
        try:
            sha, data = parse_get_output(r["out"])
        except ValueError as e:
            print(f"[ds_remote] --get failed: {e}", file=sys.stderr)
            return 1
        dest = Path(local)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.write_bytes(data); tmp.replace(dest)  # verified bytes only
        print(f"{local} {len(data)} bytes sha256 ok")
        return 0
    if a.bash:
        r = bash(a.bash, timeout_s=a.timeout)
        print(r["out"]); print(f"[{r['secs']}s exit={r['exit']}]", file=sys.stderr)
        return _exit_code(r)
    if a.poll or a.wait:
        job = a.poll or a.wait
        if not re.fullmatch(r"[0-9a-f]{8}", job):
            ap.error(f"invalid job id: {job!r}")
        while True:
            r = bash(f"cd /home/antigravity && if [ -f .ds_jobs/{job}.exit ]; "
                     f"then echo JOB_DONE:$(cat .ds_jobs/{job}.exit); "
                     f"else echo JOB_RUNNING; fi; tail -c 6000 .ds_jobs/{job}.log")
            m = re.search(r"JOB_DONE:(\d+)", r["out"])
            if m or a.poll:
                print(r["out"])
                if a.wait and m:
                    return min(int(m.group(1)), 255)
                return 0
            time.sleep(20)
    if not a.task:
        if a.reset:  # standalone session reset, no DeepSeek turn
            r = bash("cd /home/antigravity && rm -f .ds_session.json && echo SESSION_RESET")
            print(r["out"]); return 0 if r["ok"] else 1
        ap.error("task required")
    if a.bg:
        job = uuid.uuid4().hex[:8]
        inner = agent_cmd(a.task, a.model, a.reset).replace(
            "cd /home/antigravity && ", "")
        cmd = (f"cd /home/antigravity; mkdir -p .ds_jobs; "
               f"(setsid nohup bash -c '{inner}; echo $? > .ds_jobs/{job}.exit' "
               f"> .ds_jobs/{job}.log 2>&1 < /dev/null & echo $! > .ds_jobs/{job}.pid); "
               f"sleep 3; echo JOB_STARTED:{job}:$(cat .ds_jobs/{job}.pid); "
               f"ls -la .ds_jobs/{job}.log")
        r = bash(cmd)
        print(r["out"])
        print(f"poll: ds_remote.py --poll {job}   wait: ds_remote.py --wait {job}",
              file=sys.stderr)
        return 0 if f"JOB_STARTED:{job}" in r["out"] else _exit_code(r) or 1
    r = bash(agent_cmd(a.task, a.model, a.reset))
    print(r["out"])
    print(f"[dispatch {r['secs']}s exit={r['exit']}]", file=sys.stderr)
    return _exit_code(r)

if __name__ == "__main__":
    raise SystemExit(main())
