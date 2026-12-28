"""wrap_command must produce a single terminal-safe line that runs
multiline scripts and preserves exit status (regression: multiline
--bash scripts hung the dispatch, 2026-12-24)."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ds_daemon import extract_output, payload_sentinel, wrap_command


def run_wrapped(cmd):
    wrapped = wrap_command(cmd, "testtok123")
    assert "\n" not in wrapped
    r = subprocess.run(["bash", "-c", wrapped], capture_output=True,
                       text=True)
    return r.stdout


def test_multiline_script():
    out = run_wrapped("echo one\necho two\nx=3; echo $((x+4))")
    assert "DSSTART_testtok123" in out
    assert "one" in out and "two" in out and "7" in out
    assert "DSEND_testtok123:0:" in out


def test_exit_status_preserved():
    out = run_wrapped("echo before\nexit 7")
    assert "before" in out
    assert "DSEND_testtok123:7:" in out


def test_quotes_and_dollar():
    out = run_wrapped("echo 'a b' \"c $HOME\"; echo 'semi;colon'")
    assert "a b" in out and "semi;colon" in out
    assert "DSEND_testtok123:0:" in out


def test_no_trailing_newline_counted():
    # awk NR, not wc -l: 30th line without newline must be counted so
    # chunk fetching does not silently drop it (2026-12-28 deep test).
    out = run_wrapped("seq 1 29; printf '30-no-newline'")
    assert "DSEND_testtok123:0:30" in out


def test_sentinel_collision_and_extraction():
    tok = "abcd1234ef56"
    sentinel, _ = payload_sentinel(tok)
    assert sentinel not in wrap_command("echo hi", tok)  # echo cannot match
    buf = (f"chrome\nDSSTART_{tok}\n{sentinel}\nline1\n\n"
           f"Working on it\nDSPAYLOAD_42\nlast\nDSEND_{tok}:0:5\n")
    assert extract_output(buf, tok) == \
        "line1\n\nWorking on it\nDSPAYLOAD_42\nlast"


def test_raw_upload_chunk():
    # Raw mode: no base64 wrap, chunk lands verbatim, exit preserved;
    # unsafe charset rejected (2026-12-28 put throughput fix).
    wrapped = wrap_command("echo aGVsbG8= >> /tmp/rawtest.b64", "testtok123",
                           raw=True)
    assert "aGVsbG8=" in wrapped and "base64 -d | bash" not in wrapped
    try:
        wrap_command("echo $(id)", "testtok123", raw=True)
        raise AssertionError("raw charset not enforced")
    except ValueError:
        pass


if __name__ == "__main__":
    test_multiline_script()
    test_exit_status_preserved()
    test_quotes_and_dollar()
    test_no_trailing_newline_counted()
    test_sentinel_collision_and_extraction()
    test_raw_upload_chunk()
    print("6/6 wrap tests pass")
