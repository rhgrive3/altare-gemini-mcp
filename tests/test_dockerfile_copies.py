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
