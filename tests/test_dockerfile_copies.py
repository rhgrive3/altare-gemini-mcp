"""Guard: every local module imported by server.py must be COPYed into the image.

Regression test for the 2026-12-08 outage: approvals_log.py existed in the
repo and passed all local tests but was missing from the Dockerfile COPY
line, so the deployed image crashed at boot with ModuleNotFoundError.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_local_imports_are_copied():
    server = (ROOT / "server.py").read_text()
    dockerfile = (ROOT / "Dockerfile").read_text()
    local_modules = set()
    for m in re.finditer(r"^(?:from|import)\s+([a-zA-Z_][a-zA-Z0-9_]*)", server, re.M):
        name = m.group(1)
        if (ROOT / f"{name}.py").exists():
            local_modules.add(name)
    assert local_modules, "expected at least one local import in server.py"
    copy_lines = " ".join(
        line for line in dockerfile.splitlines() if line.strip().startswith("COPY")
    )
    missing = [n for n in sorted(local_modules) if f"{n}.py" not in copy_lines]
    assert not missing, f"local modules missing from Dockerfile COPY: {missing}"


def test_slim_base_image():
    """Guard: the image must stay on the slim Python base.

    Regression test for the 2026-12-09 redeploy failures: the fat
    Playwright base image produced a ~1.3 GB image whose layers
    repeatedly failed to download on Altare ("couldn't download
    layer 9"). The Dockerfile must not reference the Playwright base
    image again, and must explicitly install what that base used to
    provide silently (system Chrome + CJK fonts)."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    from_lines = [
        line.strip()
        for line in dockerfile.splitlines()
        if line.strip().upper().startswith("FROM ")
    ]
    assert from_lines, "Dockerfile has no FROM line"
    for line in from_lines:
        assert "playwright" not in line.lower(), (
            f"fat Playwright base image is back: {line}")
    assert "mcr.microsoft.com/playwright" not in dockerfile
    assert any("python:" in line and "slim" in line for line in from_lines), (
        f"expected a slim python base, got: {from_lines}")
    assert "google-chrome-stable" in dockerfile, (
        "system Google Chrome (channel=\"chrome\") is not installed")
    assert "fonts-noto-cjk" in dockerfile, (
        "CJK fonts missing — Chrome would render Japanese UI as tofu")
    assert "libatomic1" in dockerfile, (
        "libatomic1 missing — the Playwright driver's bundled Node "
        "needs libatomic.so.1 and python:slim does not ship it")
    assert "libstdc++6" in dockerfile, (
        "libstdc++6 missing — the Playwright driver's bundled Node "
        "needs the C++ runtime and python:slim does not ship it")


def test_usque_binary_pinned():
    """Guard: the optional WARP client (usque) is installed from
    a pinned release with a pinned sha256. warp.py supervises
    /usr/local/bin/usque when WARP_ENABLED=1; an unpinned (or
    missing) download would either break that silently at
    runtime or, worse, fetch different code than the one
    reviewed."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "/usr/local/bin/usque" in dockerfile, (
        "usque is not installed to /usr/local/bin — warp.py "
        "expects it there")
    assert "Diniboy1123/usque/releases/download" in dockerfile, (
        "usque is not downloaded from the pinned GitHub release")
    assert ("4117e20695078af9c11edecd1a826c009bbc7ea0b7f64458612b4"
            "198910bc313") in dockerfile, (
        "the pinned usque sha256 (v4.2.1 linux_amd64 zip) is "
        "missing from the Dockerfile")
    assert "sha256sum -c" in dockerfile, (
        "the usque download is not checksum-verified at build "
        "time")
