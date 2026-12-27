#!/usr/bin/env python3
"""Original-file transfer between Muse VM and Antigravity VM via Google Drive.

A Drive folder shared (writer) with the VM gdrive account is the
rendezvous; set DS_TRANSFER_FOLDER to its ID (no ID baked in). Typed bash channel is ~20 chars/s, so only file IDs +
sha256 cross it; bulk data moves Drive<->VM at full speed.
Live 2026-12-27: 1MB put/get sha256-exact, ~20s (dispatch-bound).

Usage:
  ds_transfer.py put LOCAL REMOTE_PATH    # Muse -> Antigravity VM
  ds_transfer.py get REMOTE_PATH LOCAL    # Antigravity VM -> Muse
Directories transfer as tar.gz, extracted at destination parent.
Env: DS_TRANSFER_FOLDER overrides the shared folder ID.
"""
import argparse, hashlib, json, os, re, subprocess, sys, tarfile, tempfile, uuid
from pathlib import Path
HERE = Path(__file__).resolve().parent
FOLDER = os.environ.get("DS_TRANSFER_FOLDER", "")  # required: shared folder ID
GWS = os.environ.get("DS_TRANSFER_GWS", "hatch_gws_cli")

def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)

def bash(cmd, timeout=900):
    r = sh([sys.executable, str(HERE / "ds_remote.py"), "--bash", cmd,
            "--timeout", str(timeout)], timeout=timeout + 180)
    if r.returncode != 0:
        raise SystemExit(f"bash dispatch failed exit={r.returncode}\n{r.stdout}\n{r.stderr}")
    return r.stdout

def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def drive_upload(local_path, name):
    r = sh([GWS, "drive", "+upload", str(local_path), "--parent", FOLDER,
            "--name", name], timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"drive upload failed: {r.stdout} {r.stderr}")
    return json.loads(r.stdout)["id"]

def drive_download(file_id, out_path):
    r = sh([GWS, "drive", "files", "get", "--params",
            json.dumps({"fileId": file_id, "alt": "media"}),
            "--output", str(out_path)], timeout=1800)
    if r.returncode != 0:
        raise SystemExit(f"drive download failed: {r.stdout} {r.stderr}")

def drive_trash(file_id):
    sh([GWS, "drive", "files", "update", "--params",
        json.dumps({"fileId": file_id}), "--json", '{"trashed":true}'], timeout=120)

def pack(local, td):
    local = Path(local); payload = Path(td) / "payload.bin"
    if local.is_dir():
        with tarfile.open(payload, "w:gz") as tar:
            tar.add(local, arcname=local.name)
        return payload, True
    payload.write_bytes(local.read_bytes())
    return payload, False

def put(local, remote):
    with tempfile.TemporaryDirectory(dir=Path.home()) as td:
        payload, is_dir = pack(local, td)
        sha, size = sha256(payload), payload.stat().st_size
        name = f"dst-{uuid.uuid4().hex[:12]}.bin"
        staged = Path(td) / name; staged.write_bytes(payload.read_bytes())
        file_id = drive_upload(staged, name)
        try:
            dest_dir = str(Path(remote).parent)
            extract = (f"mkdir -p {dest_dir} && tar xzf /tmp/dst_payload.bin -C {dest_dir}"
                       if is_dir else
                       f"mkdir -p {dest_dir} && cp /tmp/dst_payload.bin {remote}")
            # gdrive default OAuth client project quota is shared/intermittent
            # (403 RATE_LIMIT_EXCEEDED live); retry with backoff.
            out = bash(f"for i in 1 2 3 4 5 6; do gdrive readonly download {file_id} "
                       f"-o /tmp/dst_payload.bin && break; sleep 20; done && "
                       f"echo SHA:$(sha256sum /tmp/dst_payload.bin | cut -d' ' -f1) && "
                       f"{extract} && rm -f /tmp/dst_payload.bin && echo PUT_OK")
            if f"SHA:{sha}" not in out or "PUT_OK" not in out:
                raise SystemExit(f"remote verify failed:\n{out}")
        finally:
            drive_trash(file_id)
        print(f"put ok: {local} -> {remote} ({size} bytes, sha256 verified, via Drive)")

def get(remote, local):
    local = Path(local)
    out = bash(
        f"if [ -d {remote} ]; then tar czf /tmp/dst_payload.bin -C {Path(remote).parent} "
        f"{Path(remote).name}; echo ISDIR:1; else cp {remote} /tmp/dst_payload.bin; echo ISDIR:0; fi; "
        f"echo SHA:$(sha256sum /tmp/dst_payload.bin | cut -d' ' -f1); "
        f"for i in 1 2 3 4 5 6; do gdrive mutate upload /tmp/dst_payload.bin "
        f"--parent {FOLDER} && break; sleep 20; done; "
        f"rm -f /tmp/dst_payload.bin")
    sha = file_id = None; is_dir = False
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("SHA:"): sha = line[4:].strip()
        elif line.startswith("ISDIR:"): is_dir = line.endswith("1")
        m = re.search(r"\(ID: ([^)]+)\)", line)
        if m: file_id = m.group(1)
    if not sha or not file_id:
        raise SystemExit(f"remote upload failed:\n{out}")
    try:
        with tempfile.TemporaryDirectory(dir=Path.home()) as td:
            payload = Path(td) / "payload.bin"
            drive_download(file_id, payload)
            if sha256(payload) != sha:
                raise SystemExit("sha256 mismatch after download")
            if is_dir:
                local.parent.mkdir(parents=True, exist_ok=True)
                with tarfile.open(payload) as tar:
                    tar.extractall(local.parent)
            else:
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(payload.read_bytes())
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
