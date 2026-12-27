#!/usr/bin/env python3
"""Original-file transfer between this machine and the Antigravity VM
via a shared Google Drive folder.

The typed bash channel is ~20 chars/s, so only file IDs + sha256 cross
it; bulk data moves Drive<->VM at full speed.
Live 2026-12-27: 1MB put/get sha256-exact, ~20s (dispatch-bound).

Usage:
  ds_transfer.py put LOCAL REMOTE_PATH    # this machine -> Antigravity VM
  ds_transfer.py get REMOTE_PATH LOCAL    # Antigravity VM -> this machine
Directories transfer as tar.gz, extracted at the destination parent.

Setup (once, yours to own — no IDs are baked into this repo):
  1. Create a Drive folder and share it (writer) with the Google
     account the VM's `gdrive` CLI is signed in as.
  2. export DS_TRANSFER_FOLDER=<that folder's ID>
  3. Local Drive CLI: `hatch_gws_cli` on PATH, or set DS_TRANSFER_GWS
     to your Drive CLI binary (must support the drive subcommands
     used below).
  4. In the VM: a `gdrive` CLI signed in, with
     `gdrive readonly download <id> -o <path>` and
     `gdrive mutate upload <path> --parent <folder-id>`.

Safety: every transfer stages to a unique payload name, verifies
sha256 in the VM *before* installing/extracting (put) and locally
before writing (get), and trashes the Drive copy afterwards. A missing
remote file fails fast instead of returning a stale payload.
"""
import argparse, hashlib, json, os, re, shlex, shutil, subprocess, sys
import tarfile, tempfile, uuid
from pathlib import Path
HERE = Path(__file__).resolve().parent


def _folder():
    folder = os.environ.get("DS_TRANSFER_FOLDER", "")
    if not folder:
        raise SystemExit(
            "DS_TRANSFER_FOLDER is not set: create a Drive folder shared "
            "(writer) with the VM gdrive account and export its ID")
    return folder


def _gws():
    gws = os.environ.get("DS_TRANSFER_GWS") or shutil.which("hatch_gws_cli")
    if not gws:
        raise SystemExit("Drive CLI not found: put hatch_gws_cli on PATH "
                         "or set DS_TRANSFER_GWS")
    return gws


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def bash(cmd, timeout=900):
    r = sh([sys.executable, str(HERE / "ds_remote.py"), "--bash", cmd,
            "--timeout", str(timeout)], timeout=timeout + 900)
    if r.returncode != 0:
        raise SystemExit(f"bash dispatch failed exit={r.returncode}\n{r.stdout}\n{r.stderr}")
    return r.stdout


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def drive_upload(local_path, name):
    r = sh([_gws(), "drive", "+upload", str(local_path), "--parent",
            _folder(), "--name", name], timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"drive upload failed: {r.stdout} {r.stderr}")
    return json.loads(r.stdout)["id"]


def drive_download(file_id, out_path):
    r = sh([_gws(), "drive", "files", "get", "--params",
            json.dumps({"fileId": file_id, "alt": "media"}),
            "--output", str(out_path)], timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"drive download failed: {r.stdout} {r.stderr}")


def drive_trash(file_id):
    r = sh([_gws(), "drive", "files", "update", "--params",
            json.dumps({"fileId": file_id}), "--json", '{"trashed":true}'],
           timeout=120)
    if r.returncode != 0:
        print(f"warning: could not trash Drive copy {file_id}: "
              f"{r.stdout} {r.stderr}", file=sys.stderr)


def pack(local, td):
    local = Path(local); payload = Path(td) / "payload.bin"
    if local.is_dir():
        with tarfile.open(payload, "w:gz") as tar:
            tar.add(local, arcname=local.name)
        return payload, True
    shutil.copyfile(local, payload)
    return payload, False


def _qpath(remote):
    if remote == "~":
        return '"$HOME"'
    if remote.startswith("~/"):
        return '"$HOME"/' + shlex.quote(remote[2:])
    return shlex.quote(remote)


def build_put_cmd(file_id, remote, is_dir, sha, payload):
    """VM-side put: download (retrying Drive quota 403s), verify sha256
    BEFORE installing/extracting, clean up the payload either way."""
    dest_dir = _qpath(str(Path(remote).parent))
    extract = (f"mkdir -p {dest_dir} && tar xzf {payload} -C {dest_dir}"
               if is_dir else
               f"mkdir -p {dest_dir} && cp {payload} {_qpath(remote)}")
    return (f"rm -f {payload}; ok=0; "
            f"for i in 1 2 3 4 5 6; do "
            f"gdrive readonly download {shlex.quote(file_id)} -o {payload} "
            f"&& {{ ok=1; break; }}; sleep 20; done; "
            f"if [ $ok = 1 ] && [ \"$(sha256sum {payload} | cut -d' ' -f1)\" "
            f"= {shlex.quote(sha)} ]; then echo SHA_OK; {extract} "
            f"&& {{ echo PUT_OK; put_ok=1; }}; "
            f"else echo SHA_OR_DOWNLOAD_FAILED; fi; "
            f"rm -f {payload}; [ \"${{put_ok:-0}}\" = 1 ]")


def build_get_cmd(remote, folder, payload):
    """VM-side get: fail fast on a missing remote path (never stage a
    stale payload), then upload with quota retries."""
    q = _qpath(remote)
    parent = _qpath(str(Path(remote).parent))
    name = shlex.quote(Path(remote).name)
    return (f"rm -f {payload}; "
            f"if [ ! -e {q} ]; then echo REMOTE_MISSING; exit 3; fi; "
            f"if [ -d {q} ]; then tar czf {payload} -C {parent} {name} "
            f"&& echo ISDIR:1; else cp {q} {payload} && echo ISDIR:0; fi "
            f"|| {{ echo STAGE_FAILED; exit 4; }}; "
            f"echo SHA:$(sha256sum {payload} | cut -d' ' -f1); ok=0; "
            f"for i in 1 2 3 4 5 6; do "
            f"gdrive mutate upload {payload} --parent {shlex.quote(folder)} "
            f"&& {{ ok=1; break; }}; sleep 20; done; "
            f"rm -f {payload}; [ $ok = 1 ] || {{ echo UPLOAD_FAILED; exit 5; }}")


def _preflight():
    """Fail with setup instructions, not a cryptic 404 / retry loop,
    when the shared folder or the VM gdrive login is missing
    (both were absent live on 2026-12-28)."""
    folder = _folder(); _gws()
    r = sh([_gws(), "drive", "files", "get", "--params",
            json.dumps({"fileId": folder, "fields": "id,name,mimeType"})],
           timeout=120)
    if r.returncode != 0:
        raise SystemExit(
            "DS_TRANSFER_FOLDER does not resolve in the local Drive "
            "account: create the shared folder there, share it (writer) "
            "with the VM gdrive account, and export its ID. "
            f"Drive said: {(r.stdout or r.stderr).strip()[:300]}")
    out = bash("gdrive auth status 2>&1; true")
    if "Not logged in" in out or "no credentials" in out:
        raise SystemExit(
            "VM gdrive CLI is not logged in: run `gdrive auth login` in "
            "the Antigravity VM terminal (interactive OAuth, account "
            "that the shared folder was shared with), then retry.")


def put(local, remote):
    if not Path(local).exists():
        raise SystemExit(f"local path does not exist: {local}")
    _preflight()  # fail before packing/uploading anything
    with tempfile.TemporaryDirectory(dir=Path.home()) as td:
        payload, is_dir = pack(local, td)
        sha, size = sha256(payload), payload.stat().st_size
        name = f"dst-{uuid.uuid4().hex[:12]}.bin"
        file_id = drive_upload(payload, name)
        try:
            vm_payload = f"/tmp/dst_{uuid.uuid4().hex[:12]}.bin"
            out = bash(build_put_cmd(file_id, remote, is_dir, sha, vm_payload))
            if "SHA_OK" not in out or "PUT_OK" not in out:
                raise SystemExit(f"remote verify/install failed:\n{out}")
        finally:
            drive_trash(file_id)
        print(f"put ok: {local} -> {remote} ({size} bytes, sha256 verified, via Drive)")


def get(remote, local):
    local = Path(local)
    folder = _folder(); _preflight()
    vm_payload = f"/tmp/dst_{uuid.uuid4().hex[:12]}.bin"
    out = bash(build_get_cmd(remote, folder, vm_payload))
    sha = file_id = None; is_dir = False
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("SHA:"): sha = line[4:].strip()
        elif line.startswith("ISDIR:"): is_dir = line.endswith("1")
        m = re.search(r"\(ID: ([^)]+)\)", line)
        if m: file_id = m.group(1)
    if not sha or not re.fullmatch(r"[0-9a-f]{64}", sha) or not file_id:
        raise SystemExit(f"remote upload failed:\n{out}")
    try:
        with tempfile.TemporaryDirectory(dir=Path.home()) as td:
            payload = Path(td) / "payload.bin"
            drive_download(file_id, payload)
            if sha256(payload) != sha:
                raise SystemExit("sha256 mismatch after download")
            local.parent.mkdir(parents=True, exist_ok=True)
            if is_dir:
                with tarfile.open(payload) as tar:
                    tar.extractall(local.parent, filter="data")
            else:
                tmp = local.with_name(local.name + ".part")
                shutil.copyfile(payload, tmp); tmp.replace(local)
            print(f"get ok: {remote} -> {local} ({payload.stat().st_size} bytes, sha256 verified, via Drive)")
    finally:
        drive_trash(file_id)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("direction", choices=["put", "get"])
    ap.add_argument("src"); ap.add_argument("dst")
    a = ap.parse_args()
    (put if a.direction == "put" else get)(a.src, a.dst)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
