"""Full PDF/A-2b validation with the veraPDF command, for tests that run when it is installed."""

import shutil
import subprocess
from pathlib import Path

import pytest

needs_verapdf = pytest.mark.skipif(
    shutil.which("verapdf") is None, reason="veraPDF CLI not on PATH"
)


def assert_verapdf_accepts(pdf_bytes: bytes, target: Path) -> None:
    """Write ``pdf_bytes`` to ``target`` and check it."""
    target.write_bytes(pdf_bytes)
    result = subprocess.run(
        [shutil.which("verapdf"), "--flavour", "2b", "--format", "text", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0 and result.stdout.startswith("PASS"), result.stdout + result.stderr
