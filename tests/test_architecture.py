"""ARCHITECTURE.md keeps up with the code: every module has a code-map row, every named path exists."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAP = (ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")


def code_map_rows() -> set[str]:
    """The module paths in the first column of the tables under "## Code map"."""
    section = MAP.split("\n## Code map\n", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| `([\w./-]+\.py)` \|", section, flags=re.MULTILINE))


def test_every_module_has_a_row_in_the_code_map():
    modules = {
        path.relative_to(ROOT).as_posix() for path in (ROOT / "src" / "ocrd_v2").rglob("*.py")
    }

    assert modules - code_map_rows() == set(), "add these modules to the code map in ARCHITECTURE.md"


def test_every_python_path_in_the_map_exists():
    paths = set(re.findall(r"`([\w./-]+\.py)`", MAP))

    missing = {path for path in paths if not (ROOT / path).is_file()}

    assert paths
    assert missing == set(), "ARCHITECTURE.md names files that do not exist"
