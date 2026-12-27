"""Offline tests for --put/--get parsing/quoting and ds_transfer command
builders (regressions from the 2026-12-28 deep test: stale payload on
missing remote file, verify-after-install, garbage local write)."""
import base64
import hashlib
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ds_remote import _qpath, _upload_chunks, parse_get_output
from ds_transfer import build_get_cmd, build_put_cmd


def test_parse_get_output_ok():
    data = b"hello\x00world" * 100
    sha = hashlib.sha256(data).hexdigest()
    out = f"{sha}  /tmp/x.bin\n" + base64.encodebytes(data).decode()
    assert parse_get_output(out) == (sha, data)


def test_parse_get_output_rejects_errors():
    sha = hashlib.sha256(b"x").hexdigest()
    for bad in ("sha256sum: /nope: No such file or directory",
                f"{sha}  /tmp/x\n!!!not-base64!!!",
                f"{'0' * 64}  /tmp/x\n" + base64.b64encode(b"x").decode(),
                ""):
        try:
            parse_get_output(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted bad --get output: {bad[:40]!r}")


def test_qpath_and_upload_chunks():
    assert _qpath("~") == '"$HOME"'
    assert _qpath("~/a b.txt") == '"$HOME"/\'a b.txt\''
    cmds = _upload_chunks(b"x" * 5000, "/tmp/a b/y.bin")
    assert cmds[0].startswith("mkdir -p '/tmp/a b' && echo ")
    assert "'/tmp/a b/y.bin'.b64" in cmds[0]
    assert cmds[-1].endswith("sha256sum '/tmp/a b/y.bin'")
    # empty file still produces a valid decode command
    assert _upload_chunks(b"", "~/x.bin")[0].startswith('mkdir -p "$HOME"')


def test_transfer_put_verifies_before_install():
    cmd = build_put_cmd("fileid", "/tmp/dest dir/f.bin", False,
                        "a" * 64, "/tmp/dst_test.bin")
    assert cmd.index("sha256sum") < cmd.index("cp /tmp/dst_test.bin")
    assert "SHA_OR_DOWNLOAD_FAILED" in cmd
    assert "'/tmp/dest dir/f.bin'" in cmd


def test_transfer_get_missing_fails_fast():
    cmd = build_get_cmd("/tmp/nope.bin", "folder", "/tmp/dst_test.bin")
    assert cmd.index("REMOTE_MISSING") < cmd.index("SHA:")
    assert "rm -f /tmp/dst_test.bin" in cmd.split("REMOTE_MISSING")[0]


def test_transfer_cmds_run_locally_with_fake_gdrive(tmp_path=None):
    # Simulate the VM side with a fake gdrive on PATH.
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "bin").mkdir()
        fake = td / "bin" / "gdrive"
        fake.write_text(
            "#!/bin/bash\n"
            f'if [ "$1" = readonly ]; then cp {td}/cloud.bin "$5"; exit 0; fi\n'
            f'if [ "$1" = mutate ]; then cp "$3" {td}/cloud.bin; '
            'echo "uploaded (ID: fake123)"; exit 0; fi\n'
            "exit 9\n")
        fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{td}/bin:" + os.environ["PATH"]}
        (td / "cloud.bin").write_bytes(b"payload-bytes")
        dest = td / "out dir" / "f.bin"
        payload = str(td / "p.bin")
        # wrong sha: must not install, must exit nonzero
        r = subprocess.run(["bash", "-c", build_put_cmd(
            "fake123", str(dest), False, "0" * 64, payload)],
            capture_output=True, text=True, env=env)
        assert r.returncode != 0 and not dest.exists(), r.stdout
        # right sha: installs
        sha = hashlib.sha256(b"payload-bytes").hexdigest()
        r = subprocess.run(["bash", "-c", build_put_cmd(
            "fake123", str(dest), False, sha, payload)],
            capture_output=True, text=True, env=env)
        assert r.returncode == 0 and dest.read_bytes() == b"payload-bytes"
        # get missing: fail fast, stale payload removed, no SHA line
        Path(payload).write_bytes(b"STALE")
        r = subprocess.run(["bash", "-c", build_get_cmd(
            str(td / "nope.bin"), "folder", payload)],
            capture_output=True, text=True, env=env)
        assert r.returncode == 3 and "SHA:" not in r.stdout
        assert not Path(payload).exists()


if __name__ == "__main__":
    test_parse_get_output_ok()
    test_parse_get_output_rejects_errors()
    test_qpath_and_upload_chunks()
    test_transfer_put_verifies_before_install()
    test_transfer_get_missing_fails_fast()
    test_transfer_cmds_run_locally_with_fake_gdrive()
    print("6/6 transfer/remote tests pass")
