"""Checks for file transfer both ways (feature 4), server helpers.

Unit-level only (no browser): the attach/download driver paths need
the live DOM, but the parts that must NEVER be wrong — the upload
jail, the size caps, the download packaging — are pure helpers in
server.py and are covered here:

  - _safe_upload_name: plain names pass; directory parts (either
    separator) are stripped; "", ".", ".." are rejected
  - _write_upload_content: round-trips bytes into UPLOAD_DIR;
    traversal filenames land INSIDE UPLOAD_DIR under their basename;
    invalid base64 refused; content over the 10 MiB cap refused
  - _package_download: a small file returns inline base64 that
    round-trips; a file over the 5 MiB return cap returns
    content_base64=None, a note, and the saved path

Run with the venv python (fastmcp + playwright + httpx):
    python3 tests/test_file_transfer.py
Exits non-zero on the first failed check.
"""

import base64
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="gemini-mcp-ft-")
os.environ["MCP_TOKEN"] = "file-transfer-test-token"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "files")
os.environ["JOBS_FILE"] = os.path.join(_TMP, "jobs.json")
os.environ["PROFILE_DIR"] = os.path.join(_TMP, "profile")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "profiles")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import server  # noqa: E402


def check(name, got, want):
    if got != want:
        raise AssertionError(f"{name}: got {got!r}, want {want!r}")
    print(f"ok: {name}")


def check_raises(name, fn):
    try:
        fn()
    except ValueError:
        print(f"ok: {name}")
        return
    raise AssertionError(f"{name}: expected ValueError, none raised")


def main():
    up = server.UPLOAD_DIR

    # -- filename jail --------------------------------------------------
    check("plain name", server._safe_upload_name("report.pdf"),
          "report.pdf")
    check("posix traversal stripped",
          server._safe_upload_name("../../etc/passwd"), "passwd")
    check("windows traversal stripped",
          server._safe_upload_name("..\\..\\win.ini"), "win.ini")
    check("nested path stripped",
          server._safe_upload_name("a/b/c.txt"), "c.txt")
    for bad in ("", ".", "..", "/", "\\\\"):
        check_raises(f"name rejected: {bad!r}",
                     lambda b=bad: server._safe_upload_name(b))

    # -- content write: round-trip + jail + caps -------------------------
    payload = b"hello gemini\x00\x01\x02"
    encoded = base64.b64encode(payload).decode("ascii")
    path, size = server._write_upload_content("note.bin", encoded)
    check("written size", size, len(payload))
    check("written inside UPLOAD_DIR",
          os.path.dirname(os.path.abspath(path)),
          os.path.abspath(up))
    with open(path, "rb") as fh:
        check("written bytes round-trip", fh.read(), payload)

    path2, _ = server._write_upload_content("../../evil.txt", encoded)
    check("traversal write jailed to basename",
          os.path.basename(path2), "evil.txt")
    check("traversal write inside UPLOAD_DIR",
          os.path.dirname(os.path.abspath(path2)),
          os.path.abspath(up))
    check("nothing written outside",
          os.path.exists(os.path.join(_TMP, "evil.txt")), False)

    check_raises("invalid base64 refused",
                 lambda: server._write_upload_content(
                     "x.bin", "!!! not base64 !!!"))
    over = base64.b64encode(
        b"z" * (server.MAX_UPLOAD_CONTENT_BYTES + 1)).decode("ascii")
    check_raises("over-cap content refused",
                 lambda: server._write_upload_content("big.bin", over))
    check("over-cap file not written",
          os.path.exists(os.path.join(up, "big.bin")), False)

    # -- download packaging ----------------------------------------------
    small = os.path.join(_TMP, "small.bin")
    with open(small, "wb") as fh:
        fh.write(payload)
    pkg = server._package_download(small)
    check("small download filename", pkg["filename"], "small.bin")
    check("small download size", pkg["size"], len(payload))
    check("small download content round-trips",
          base64.b64decode(pkg["content_base64"]), payload)

    big = os.path.join(_TMP, "big.bin")
    with open(big, "wb") as fh:
        fh.write(b"y" * (server.MAX_DOWNLOAD_RETURN_BYTES + 1))
    pkg = server._package_download(big)
    check("big download has no inline content",
          pkg["content_base64"], None)
    check("big download keeps saved_path", pkg["saved_path"], big)
    check("big download explains itself",
          "cap" in pkg.get("note", ""), True)

    print("all file-transfer checks passed")


if __name__ == "__main__":
    main()
